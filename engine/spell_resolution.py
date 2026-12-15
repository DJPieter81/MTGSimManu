"""
Resolution manager — extracted from engine/game_state.py (Commit 5a).

Owns stack resolution and ETB/spell-effect execution:
- resolve_stack: pop the top StackItem, branch by type (spell vs
  activated/triggered ability), dispatch to spell effects or the
  ability effect closure. Handles storm / cascade / flashback /
  rebound / evoke-sac / escape-sac post-resolution transitions.
- _handle_permanent_etb: pre-ETB modal choice + generic ETB
  registry fan-out for permanents entering the battlefield.
- _resolve_living_end: mass-reanimate (exile battlefield creatures,
  return all creature cards from graveyards to battlefield under
  owner's control).
- _execute_spell_effects: dispatch instants/sorceries to the
  EFFECT_REGISTRY or to generic oracle-text-driven fallbacks.
- _blink_permanent: exile-then-return for Ephemerate / Whirlwind-of-
  Thought-style effects, preserving counters + re-triggering ETB.

Methods are static and take game: GameState as the first argument,
matching the SBAManager / CombatManager / CastManager pattern. The
old SpellResolutionMixin stub in this file has been deleted.
"""
from __future__ import annotations

import re
import random
from typing import TYPE_CHECKING, List

from .cards import CardType, Keyword, Supertype, Ability, AbilityType
from .card_effects import EFFECT_REGISTRY, EffectTiming
from .stack import StackItem, StackItemType
from . import rules_query as _rules_query

if TYPE_CHECKING:
    from .cards import CardInstance
    from .game_state import GameState


# The colours of mana sunburst counts (CR 702.44a, 105.1): colourless mana
# is no colour.
_MANA_COLOURS = frozenset("WUBRG")


def _enter_with_sunburst(game: "GameState", card: "CardInstance",
                         item: StackItem) -> None:
    """Sunburst (CR 702.44a): a permanent entering from the stack gets a
    counter for each colour of mana spent to cast it -- +1/+1 counters if
    it enters as a creature, charge counters otherwise. The colours are the
    ones its cast recorded (`StackItem.colors_spent`)."""
    colours = len(set(item.colors_spent or ()) & _MANA_COLOURS)
    if card.effective_is_creature:
        kind = "+1/+1"
        if colours:
            card.add_plus_counters(colours, game)
    else:
        kind = "charge"
        if colours:
            card.other_counters["charge"] = (
                card.other_counters.get("charge", 0) + colours)
    game.log.append(f"T{game.display_turn} P{item.controller+1}: "
                    f"{card.name} enters with {colours} {kind} counter(s) "
                    f"(sunburst)")


def uncounterable_restated(game: "GameState", controller: int, card) -> bool:
    """CR 101.2, restated for the auditors from the raw parsed effects, not
    from `rules_query.spell_can_be_countered`: the spell's own STATIC stack
    host flagged `uncounterable`, or a battlefield permanent's printed
    static "<description> can't be countered" whose description (zone
    stack; any of its types, none of its excluded types; "you control")
    names the spell. Observes only."""
    from .effect_model import DurationKind, Modification, ModKind
    from .effect_spec import HostKind, Verb, iter_specs
    faces = getattr(getattr(card.template, "effects", None), "faces", None)
    if faces and any(h.kind is HostKind.STATIC and h.from_zone == "stack"
                     and "uncounterable" in h.flags for h in faces[0]):
        return True
    types = {ct.value for ct in card.template.card_types}
    for p in game.players:
        for perm in p.battlefield:
            pf = getattr(getattr(perm.template, "effects", None), "faces", None)
            if not pf:
                continue
            face = pf[1] if getattr(perm, "is_transformed", False) \
                and len(pf) > 1 else pf[0]
            for h in face:
                if h.kind is not HostKind.STATIC or h.from_zone != "battlefield":
                    continue
                for s in iter_specs(h.specs):
                    m = s.payload
                    if s.verb is not Verb.CONTINUOUS or s.residue \
                            or not isinstance(m, Modification) \
                            or m.kind is not ModKind.PROHIBIT \
                            or m.action != "be_countered" or s.condition \
                            or s.subject is None:
                        continue
                    f = dict(getattr(s.subject, "filter", None) or ())
                    if set(f) - {"zone", "types", "not_types", "controller"} \
                            or f.get("zone") != "stack" \
                            or f.get("controller") not in (None, "you") \
                            or (s.duration is not None and s.duration.kind
                                is not DurationKind.WHILE_SOURCE_ON_BATTLEFIELD):
                        continue
                    if f.get("controller") == "you" and perm.controller != controller:
                        continue
                    if f.get("types") and not types & set(f["types"]):
                        continue
                    if f.get("not_types") and types & set(f["not_types"]):
                        continue
                    return True
    return False


def _audit_uncounterable(game: "GameState", stack_item, card) -> None:
    """Rules audit (CR 101.2): a spell moved off the stack as countered is
    one that can be countered (`uncounterable_restated`). Observes only."""
    from .rules_audit import check, enabled
    if not enabled():
        return
    check("101.2/uncounterable",
          not uncounterable_restated(game, stack_item.controller, card),
          f"{card.name} countered though it can't be countered", game=game)


def _audit_sunburst(game: "GameState", card: "CardInstance",
                    item: StackItem) -> None:
    """CR 702.44a, restated from the stack item's raw record of the mana
    spent: a sunburst permanent that entered from the stack carries at
    least one counter of its kind (+1/+1 as a creature, charge otherwise)
    per colour spent to cast it. Observation only."""
    from .rules_audit import enabled as _audit_on, check as _audit_check
    if not _audit_on():
        return
    spent = {c for c in (item.colors_spent or ()) if c in "WUBRG"}
    creature = CardType.CREATURE in card.effective_card_types
    have = card.plus_counters if creature \
        else card.other_counters.get("charge", 0)
    _audit_check("702.44a/sunburst", have >= len(spent),
                 f"{card.name} entered with {have} counter(s) for "
                 f"{len(spent)} colour(s) spent", game=game)


class ResolutionManager:
    """Stack resolution + permanent ETB + spell-effect dispatch."""

    @staticmethod
    def _own_destination(card: "CardInstance"):
        """Where an instant or sorcery's own text puts it as it resolves
        (CR 608.2n): (zone, position, nth) of an unconditional move of the
        spell itself in its spell host -- "shuffle ~ into its owner's
        library", "put ~ on the bottom of its owner's library", "return ~
        to its owner's hand", "exile ~". None when it prints none (a
        conditional or optional move stays with its handler): the
        graveyard."""
        from .effect_spec import RefKind, Verb
        effects = getattr(card.template, 'effects', None)
        host = effects.spell(0) if effects is not None else None
        if host is None:
            return None
        for s in host.specs:
            if (s.condition is not None or s.optional or s.alternatives
                    or s.ref is None or s.ref.kind is not RefKind.SELF):
                continue
            if s.verb is Verb.EXILE:
                return ("exile", None, None)
            d = s.dest
            if s.verb is Verb.MOVE and d is not None and \
                    d.zone in ("library", "hand"):
                return (d.zone, d.position, d.nth)
        return None

    @staticmethod
    def _audit_resolved_destination(game: "GameState",
                                    card: "CardInstance") -> None:
        """CR 608.2n, restated from the spell's raw typed specs: a resolved
        instant or sorcery whose text moves it ends in that zone, and one
        whose text does not ends in the graveyard. Observation only."""
        from . import rules_audit
        if not rules_audit.enabled():
            return
        from .effect_spec import RefKind, Verb
        host = card.template.effects.spell(0)
        printed = "graveyard"
        for s in (host.specs if host is not None else ()):
            if s.condition is None and not s.optional \
                    and s.ref is not None and s.ref.kind is RefKind.SELF:
                if s.verb is Verb.EXILE:
                    printed = "exile"
                    break
                if s.verb is Verb.MOVE and s.dest is not None \
                        and s.dest.zone in ("library", "hand"):
                    printed = s.dest.zone
                    break
        # A static "would be put into a graveyard, exile it instead" (CR
        # 614.6) puts a graveyard-bound spell into exile: the zone funnel's
        # one matcher says whether one covers it.
        replaced = (printed == "graveyard" and card.zone == "exile"
                    and game.zone_mgr.graveyard_exile_source(
                        game, card, "stack") is not None)
        rules_audit.check(
            "608.2n/resolved_spell_destination",
            card.zone == printed or replaced,
            f"{card.name} resolved into {card.zone}, its text puts it in "
            f"{printed}", game=game)

    @staticmethod
    def _move_resolved_spell_off_stack(game: "GameState", card: "CardInstance",
                                       resolved: bool = False):
        """Move an instant/sorcery off the stack to its correct zone,
        applying the alternate-cast zone-replacement effects (CR
        702.33a flashback, CR 702.86 rebound, CR 707.10a spell copy).
        `resolved`: the spell resolved, so its own instruction to move
        itself applies (CR 608.2n); a countered or fizzled spell performs
        no instruction and goes to the graveyard.

        These replacements are tied to HOW the spell was cast, not to
        how it left the stack — they apply identically whether the
        spell resolves normally or is countered. Single owner of this
        logic so both call sites (normal resolution and the
        counterspell branch in `_execute_spell_effects`) stay in sync.

        All zone mutations go through ``game.zone_mgr.move_card_from_stack``
        so that CR 614 replacement effects (e.g. Rest in Peace) can
        intercept the destination, and CR 603 zone-change triggers fire.
        """
        if getattr(card, '_is_spell_copy', False):
            # CR 707.10a, 704.5e -- a spell COPY leaving the stack ceases
            # to exist, however it was made; it never enters a zone
            # (imprint copies, storm copies).
            game.zone_mgr.move_card_from_stack(
                game, card, "expired_copy", cause="spell copy ceases (CR 707.10a)"
            )
        elif getattr(card, '_cast_with_flashback', False):
            # Flashback: exile instead of going to graveyard (CR 702.33a)
            game.zone_mgr.move_card_from_stack(
                game, card, "exile", cause="flashback resolution (CR 702.33a)"
            )
            card.has_flashback = False  # no longer has flashback
            card.flashback_granted_turn = None
        elif getattr(card, '_cast_with_harmonize', False):
            # Harmonize: exile instead of anywhere else (CR 702.180a)
            game.zone_mgr.move_card_from_stack(
                game, card, "exile", cause="harmonize (CR 702.180a)")
        elif (hasattr(card, '_rebound_controller')
              and getattr(card, '_cast_from_zone', 'hand') == 'hand'):
            # Rebound: exile instead of graveyard, cast for free next
            # upkeep. CR 702.88a scopes the replacement to a spell cast
            # FROM HAND — the free recast itself is cast from exile, so
            # it resolves into the graveyard and the loop terminates
            # after one repetition. Cards constructed directly on the
            # stack (fixtures) carry no origin and default to hand.
            game.zone_mgr.move_card_from_stack(
                game, card, "exile", cause="rebound (CR 702.86)"
            )
            if not hasattr(game, '_rebound_cards'):
                game._rebound_cards = []
            game._rebound_cards.append(card)
        else:
            own = (ResolutionManager._own_destination(card)
                   if resolved else None)
            if own is None:
                game.zone_mgr.move_card_from_stack(
                    game, card, "graveyard", cause="resolution"
                )
            else:
                zone, position, nth = own
                game.zone_mgr.move_card_from_stack(
                    game, card, zone,
                    cause="its own instruction (CR 608.2n)")
                if card.zone == "library":
                    ResolutionManager._place_in_library(game, card,
                                                        position, nth)
            if resolved:
                ResolutionManager._audit_resolved_destination(game, card)
        ResolutionManager._audit_harmonized_exiled(game, card)

    @staticmethod
    def _audit_harmonized_exiled(game: "GameState", card: "CardInstance"):
        """Rules audit (CR 702.180a), restated from the raw facts -- a card
        with a printed harmonize cost, cast from a graveyard, with no
        flashback or escape to have been cast with instead -- not from the
        routing flag: as it leaves the stack it is exiled. Observes only."""
        from . import rules_audit
        if not rules_audit.enabled():
            return
        t = card.template
        from .cast_manager import printed_flashback
        if (getattr(card, '_cast_from_zone', None) != "graveyard"
                or t.harmonize_cost is None or t.escape_cost is not None
                or printed_flashback(t)):
            return
        rules_audit.check(
            "702.180a/exiled", card.zone == "exile",
            f"{card.name}, cast from a graveyard by harmonize, left the stack "
            f"for {card.zone}", game=game)

    @staticmethod
    def _place_in_library(game: "GameState", card: "CardInstance",
                          position, nth) -> None:
        """The library position a spell's own instruction names: shuffled
        in, on the top or bottom, or Nth from the top (index 0 is the
        top; the stack exit appended the card at the bottom)."""
        library = game.players[card.owner].library
        if position == "shuffle":
            game.rng.shuffle(library)
        elif position == "top":
            library.remove(card)
            library.insert(0, card)
        elif position == "nth" and nth:
            library.remove(card)
            library.insert(min(len(library), int(nth) - 1), card)

    @staticmethod
    def _move_countered_stack_item(game: "GameState", stack_item: "StackItem",
                                    countered_card: "CardInstance"):
        """Move a countered stack item's source card to its correct
        zone. For a countered SPELL, this is the same alternate-cast
        zone-replacement logic as normal resolution (CR 702.33a/86,
        707.10a — see `_move_resolved_spell_off_stack`): countering a
        spell is one of the ways it "would be put into a graveyard
        from the stack", so the same replacement applies. For a
        countered ABILITY, the source is a permanent (already on the
        battlefield or wherever it was) — it does not move; only the
        ability itself fails to resolve. (Pre-existing behavior for
        ability items is unchanged here — out of scope for this fix.)
        """
        if stack_item.item_type == StackItemType.SPELL:
            _audit_uncounterable(game, stack_item, countered_card)
            ResolutionManager._move_resolved_spell_off_stack(game, countered_card)
        else:
            # Countered activated/triggered ability: the source is a permanent
            # still on the battlefield — it does not move (CR: abilities have
            # no physical card separate from their source permanent). The
            # ability item has already been removed from the stack by the
            # caller; no zone mutation is needed here.
            pass

    @staticmethod
    def _audit_resolution_targets(game: "GameState", item: "StackItem",
                                  card: "CardInstance") -> None:
        """Rules audit (CR 608.2b, 400.7, 702.11b, 702.16b): a spell or
        ability that goes on to resolve still has a legal target -- a
        player, or a card target still in the zone it was chosen in, the
        same object there, and one the source may target. Restated from
        the raw snapshot fields, not through the fizzle check. Observes
        only; a no-op with the audit off."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on() or not getattr(item, 'targets', None):
            return
        from .target_solver import can_be_targeted

        def _legal(tid) -> bool:
            if not isinstance(tid, int) or tid < 0:
                return True
            zone = item.target_zones.get(tid)
            if zone is None:
                return True
            tgt = game.get_card_by_id(tid)
            if tgt is None or tgt.zone != zone:
                return False
            entry = item.target_entry_seqs.get(tid)
            if entry is not None and tgt.battlefield_entry_seq != entry:
                return False
            return can_be_targeted(tgt, card, item.controller)

        _audit_check("608.2b/resolve_target",
                     any(_legal(tid) for tid in item.targets),
                     f"{card.name} resolves with every target illegal",
                     game=game)

    @staticmethod
    def _audit_priority_before_resolution(game: "GameState", item) -> None:
        """Rules audit (CR 117.3b-c, 117.4), restated from the item's own
        record and the bound seats: a spell resolves only after the player
        who doesn't control it held priority while it was the top object.
        A game with no AI bound to that seat asks no one and is not
        restated. Observes only."""
        from .rules_audit import check, enabled
        from .stack import StackItemType
        if not enabled() or item.item_type is not StackItemType.SPELL:
            return
        player_ai = getattr(game.callbacks, "player_ai", None)
        if player_ai is None or player_ai(1 - item.controller) is None:
            return
        check("117.4/priority_before_resolution", item.priority_offered,
              f"{item.source.name} resolved without P{2 - item.controller} "
              f"holding priority over it", game=game)

    @staticmethod
    def resolve_stack(game: "GameState"):
        """Resolve the top item on the stack (CR 608.2), then check
        state-based actions: once it has resolved, a player would receive
        priority (CR 117.3b, 704.3). While it resolves they wait (CR
        704.4, `sba_manager.resolving`); a resolution within another one
        leaves the check to the outermost."""
        from .sba_manager import resolving
        from .zone_events import event as _zone_event
        if game.stack.is_empty:
            return
        # What a legacy resolver moves outside the dispatcher's own
        # per-instruction events is one event (`zone_events`).
        with resolving(game), _zone_event(game):
            ResolutionManager._resolve_top(game)
        game.check_state_based_actions()

    @staticmethod
    def _resolve_top(game: "GameState"):
        """Resolve the top item on the stack."""
        if game.stack.is_empty:
            return

        item = game.stack.pop()
        outer = getattr(game, '_resolving_item', None)
        game._resolving_item = item
        try:
            ResolutionManager._resolve_item(game, item)
        finally:
            game._resolving_item = outer

    @staticmethod
    def _resolve_item(game: "GameState", item: StackItem):
        """Resolve ``item``, just taken from the top of the stack."""
        card = item.source
        template = card.template
        ResolutionManager._audit_priority_before_resolution(game, item)

        # CR 702.21a — Ward: "Whenever this permanent becomes the
        # target of a spell or ability an opponent controls, counter
        # that spell or ability unless its controller pays [cost]."
        # Checked here — for EVERY spell/ability item, right before
        # it would resolve — because ward is a property of the
        # TARGET, not of the spell/ability targeting it (unlike 1a's
        # counter-tax, which only applies to counterspells and is
        # dispatched from their own resolution branch below). Mirror
        # image of 1a's decision-maker relationship: the choice
        # belongs to THIS item's own controller (the caster who chose
        # a warded target), not to the warded permanent's controller.
        # Multiple simultaneously-targeted warded permanents each get
        # their own tax offer in target order; the first one left
        # unpaid counters the whole spell/ability immediately (CR
        # 702.21a counters the SPELL, not just that one target) and
        # stops further ward checks — there is nothing left to tax.
        # CR 603.3: a permanent spell (non-Aura creature/artifact/
        # enchantment/planeswalker) does NOT target — its ETB/attack
        # trigger does, on a separate stack object. Ward on such a
        # trigger-bound target may counter the trigger when it resolves,
        # but never the permanent spell, which still enters. Same
        # exemption the CR 608.2b fizzle branch below already applies;
        # abilities and genuinely-targeted instants/sorceries/Auras are
        # unaffected.
        _pt_ward = getattr(card.template, 'card_types', None) or []
        _is_permanent_spell_ward = any(
            t in _pt_ward for t in (CardType.CREATURE, CardType.ARTIFACT,
                                    CardType.ENCHANTMENT, CardType.PLANESWALKER))
        _is_aura_ward = getattr(card.template, 'aura_enchant_restriction', None) is not None
        # A spell that can't be countered is not countered by ward either
        # (CR 101.2, 702.21a): its controller pays nothing.
        _ward_can_counter = not (item.item_type == StackItemType.SPELL
                                 and _is_permanent_spell_ward and not _is_aura_ward) \
            and _rules_query.can_be_countered(game, item)
        from . import optional_costs as _oc
        _survives, _ward_paid_ids = (
            _oc.ward_gate(game, card, item.controller, item.targets)
            if _ward_can_counter else (True, set()))
        if not _survives:
            ResolutionManager._move_countered_stack_item(game, item, card)
            return
        # Rules audit (CR 702.21a): a spell or ability still resolving
        # paid the ward cost of every opposing permanent it targets.
        if _ward_can_counter:
            ResolutionManager._audit_ward_paid(
                game, card, item.controller, item.targets, _ward_paid_ids)

        # CR 608.2b: re-check target legality on resolution. A spell
        # whose targets are ALL illegal doesn't resolve — it fizzles
        # to the graveyard with no effect. Ported from the dead legacy
        # resolver (engine/stack.py, pre-unification); see
        # docs/proposals/resolver_sba_unification.md §5.1.
        #
        # Fizzling applies to the SPELL's own targets. A permanent spell
        # (creature/artifact/enchantment/planeswalker) that is NOT an
        # Aura enters the battlefield regardless of targets — a "when you
        # cast this spell" trigger is a separate object (CR 603.3), and
        # its target (recorded on this item and exiled by the trigger)
        # must not fizzle the permanent. Only instants, sorceries, and
        # Auras fizzle on all-illegal targets.
        # Activated and triggered abilities check their targets exactly as
        # spells do (CR 608.2b): every target illegal, the ability does
        # not resolve -- it is removed from the stack with no effect.
        _pt = getattr(card.template, 'card_types', None) or []
        _is_permanent_spell = any(
            t in _pt for t in (CardType.CREATURE, CardType.ARTIFACT,
                               CardType.ENCHANTMENT, CardType.PLANESWALKER))
        _is_aura = getattr(card.template, 'aura_enchant_restriction', None) is not None
        _fizzle_eligible = not (_is_permanent_spell and not _is_aura)
        _is_ability = item.item_type in (StackItemType.ACTIVATED_ABILITY,
                                         StackItemType.TRIGGERED_ABILITY)
        _targets_checked = bool(item.targets) and (
            _is_ability or (item.item_type == StackItemType.SPELL
                            and _fizzle_eligible))
        if _targets_checked and ResolutionManager._spell_fizzles(game, item):
            if _is_ability:
                game.log.append(
                    f"T{game.display_turn}: {card.name}'s ability fizzles "
                    f"(all targets illegal, CR 608.2b)")
                return
            game.log.append(
                f"T{game.display_turn}: {card.name} fizzles "
                f"(all targets illegal, CR 608.2b)")
            # CR 702.33a / 702.86 / 707.10a: the same zone-replacement
            # effects that apply on normal resolution also apply when a
            # spell fizzles — "fizzle to the graveyard" is still a
            # "would be put into a graveyard from the stack" event.
            # Delegate to the single-owner helper so both code paths
            # stay in sync and route through the zone funnel.
            ResolutionManager._move_resolved_spell_off_stack(game, card)
            return
        # Rules audit (CR 608.2b / 400.7 / 702.11b / 702.16b): what goes on
        # to resolve still has a legal target.
        if _targets_checked:
            ResolutionManager._audit_resolution_targets(game, item, card)

        # Only log "Resolve" for spells — not for triggered/activated abilities
        if item.item_type == StackItemType.SPELL:
            game.log.append(f"T{game.display_turn}: Resolve {card.name}")

        if item.item_type == StackItemType.SPELL:
            if CardType.INSTANT in template.card_types or CardType.SORCERY in template.card_types:
                game._execute_spell_effects(item)
                # Kicker (CR 702.33) additive payoff: a kicked spell whose
                # "if it was kicked, <clause>" rider is a standalone effect
                # resolves that clause after its base. Gated to the
                # combat-prevention class (idempotent turn flags) — the
                # count-modifier (Consult) and when-cast (Sowing) shapes
                # resolve at their own seams, so this never double-fires.
                if getattr(item, 'kick_count', 0) and template.kicked_clause:
                    from .oracle_parser import parse_combat_prevention
                    if parse_combat_prevention(template.kicked_clause):
                        from .oracle_resolver import resolve_spell_from_oracle
                        resolve_spell_from_oracle(
                            game, card, item.controller, item.targets,
                            oracle_override=template.kicked_clause)
                # Storm and cascade are cast triggers: they went on the
                # stack above this spell as it was cast and have resolved
                # already, storm's copies too (CR 702.40a, 702.85a;
                # CastManager.put_cast_triggers).
                ResolutionManager._move_resolved_spell_off_stack(
                    game, card, resolved=True)
            else:
                # Permanent enters battlefield
                card.controller = item.controller
                # Cascade is a cast trigger (CR 702.85a): it and the spell it
                # cast went on the stack above this one and resolved first,
                # so a cascaded mass effect never saw this permanent.
                card.enter_battlefield()
                # Leaving the battlefield dropped the card's game reference
                # (`ZoneManager._cleanup_leaving_battlefield`); a permanent
                # that enters belongs to this game again.
                card._game_state = game
                game.players[item.controller].battlefield.append(card)
                game.zone_mgr._audit_entry_counters(game, card)
                # Place counters for X-cost permanents. "Enters with X
                # counters" is the permanent's own entry effect (CR 107.3,
                # 614.1c), so the engine places them here for every such
                # permanent; a dedicated ETB handler runs afterwards and may
                # READ or SPEND the counters but never places them again.
                if item.x_value > 0 and template.x_cost_data:
                    has_dedicated_etb = EFFECT_REGISTRY.has_handler(
                        template.name, EffectTiming.ETB)
                    x_info = template.x_cost_data
                    effect = x_info.get("effect", "")
                    if effect == "charge_counters" and not has_dedicated_etb:
                        card.other_counters["charge"] = item.x_value
                        game.log.append(
                            f"T{game.display_turn} P{item.controller+1}: "
                            f"{card.name} enters with {item.x_value} charge counter(s)")
                    elif effect == "plus1_counters":
                        card.add_plus_counters(item.x_value, game)
                        game.log.append(
                            f"T{game.display_turn} P{item.controller+1}: "
                            f"{card.name} enters with {item.x_value} +1/+1 counter(s)")
                        # Rules audit (CR 107.3 / 614.1c): it carries them.
                        from .rules_audit import check as _audit_check
                        _audit_check("107.3/x_counters",
                                     card.plus_counters >= item.x_value,
                                     f"{card.name} cast for X={item.x_value} carries "
                                     f"{card.plus_counters} +1/+1 counter(s) on entry",
                                     game=game)
                if Keyword.SUNBURST in template.keywords:
                    _enter_with_sunburst(game, card, item)
                    _audit_sunburst(game, card, item)
                game._handle_permanent_etb(card, item.controller, item=item)
                # Evoke: sacrifice after ETB triggers
                if getattr(card, '_evoked', False):
                    if card in game.players[item.controller].battlefield:
                        game.zone_mgr.move_card_to_graveyard(
                            game, card, cause="evoke sacrifice"
                        )
                        game.log.append(f"T{game.display_turn} P{item.controller+1}: "
                                       f"{card.name} sacrificed (evoke)")
                # Phlage sacrifice-unless-escaped: if cast normally (not escaped),
                # sacrifice after ETB trigger resolves
                if (template.escape_cost is not None
                        and not getattr(card, '_escaped', False)):
                    if card in game.players[item.controller].battlefield:
                        game.zone_mgr.move_card_to_graveyard(
                            game, card, cause="sacrifice (not escaped)"
                        )
                        game.log.append(f"T{game.display_turn} P{item.controller+1}: "
                                       f"{card.name} sacrificed (not escaped)")

        elif item.item_type in (StackItemType.ACTIVATED_ABILITY,
                                 StackItemType.TRIGGERED_ABILITY):
            if item.ability and item.ability.effect:
                item.ability.effect(game, item.source, item.controller, item.targets)
            elif item.effect:
                item.effect(game, item.source, item.controller, item.targets)


    @staticmethod
    def _spell_fizzles(game: "GameState", item: StackItem) -> bool:
        """CR 608.2b — true when EVERY target chosen for the spell or
        activated ability is now illegal, in which case it doesn't
        resolve.

        Target-entry shapes handled (see ai/ev_player._choose_targets
        and ai/response.py for the producers):

        * negative int (``-1`` face marker): a player target. Players
          remain legal targets while the game is live — the game-over
          path never reaches resolution — so these always count as
          valid.
        * positive int: instance_id of a card. Legal iff it is still
          the object that was targeted and may still be targeted
          (`_card_target_still_legal`, against the snapshot taken when
          it was chosen: ``StackItem.target_zones`` /
          ``target_entry_seqs``).
        * anything else (direct object ref, player index without a
          snapshot, items built outside CastManager e.g. in tests):
          cannot be proven illegal — counts as valid, so the spell
          resolves. Fizzling is only ever asserted on positive
          evidence.
        """
        for tid in item.targets:
            if not isinstance(tid, int) or tid < 0:
                return False  # player target / object ref — valid
            if ResolutionManager._card_target_still_legal(game, item, tid):
                return False
        return True  # every target verifiably illegal now

    @staticmethod
    def _card_target_still_legal(game: "GameState", item: StackItem,
                                 tid: int) -> bool:
        """CR 608.2b for one card target: it is still the object that was
        targeted -- in its snapshot zone and, on the battlefield, the same
        entry (CR 400.7: a permanent that left and returned is a new
        object) -- and the source may still target it (hexproof 702.11b,
        protection 702.16b; `target_solver.can_be_targeted`). A target with
        no snapshot cannot be proven illegal and counts as legal."""
        cast_zone = item.target_zones.get(tid)
        if cast_zone is None:
            return True  # no snapshot — can't prove illegal
        target = game.get_card_by_id(tid)
        if target is None or target.zone != cast_zone:
            return False
        entry = item.target_entry_seqs.get(tid)
        if entry is not None and target.battlefield_entry_seq != entry:
            return False
        from .target_solver import can_be_targeted
        return can_be_targeted(target, item.source, item.controller)

    @staticmethod
    def _audit_ward_paid(game, source, controller, target_ids, paid_ids,
                         countered: bool = False) -> None:
        """Rules audit (CR 702.21a): a spell or ability that goes on to
        resolve paid the ward of every opposing permanent it targets.
        Restated from the raw typed fields (both cost parts), not through
        the gate's own predicate."""
        from .rules_audit import enabled as _audit_on, check as _audit_check
        if not _audit_on() or countered:
            return
        for _tid in list(target_ids or ()):
            _t = (game.get_card_by_id(_tid)
                  if isinstance(_tid, int) and _tid >= 0 else None)
            if _t is None or _t.zone != "battlefield" or _t.controller == controller:
                continue
            _owes = ((getattr(_t.template, 'ward_cost', 0) or 0) > 0
                     or (getattr(_t.template, 'ward_life_cost', 0) or 0) > 0)
            _audit_check("702.21a/ward_paid", not _owes or _tid in paid_ids,
                         f"{source.name} resolves through {_t.name}'s unpaid ward",
                         game=game)

    @staticmethod
    def _handle_permanent_etb(game: "GameState", card: CardInstance, controller: int,
                               item: "StackItem" = None):
        """Handle all enter-the-battlefield effects for a permanent.

        `item` — the resolving StackItem whose `targets` (list of
        instance_ids declared at cast time) must be threaded through to
        card-specific ETB handlers. Passing None (reanimation, blink,
        Living End) means no declared target; handlers fall back to
        oracle-driven pickers.
        """
        from . import rules_audit
        rules_audit.note_enter(card)            # CR 603.6a invariants read it
        template = card.template

        # Aura attachment (CR 303.4a): an Aura entering the battlefield
        # becomes attached to a legal object chosen by its "Enchant <quality>"
        # ability. Before this, Auras resolved as inert enchantments attached
        # to nothing — a mana Aura granted no mana at all.
        if getattr(template, 'aura_enchant_restriction', None):
            from .permanent_effects import PermanentEffects
            PermanentEffects.attach_aura(game, card, controller)

        # Modular (CR 702.43): enters with N +1/+1 counters.
        # Keyed on Keyword.MODULAR in template.keywords (populated at DB load via
        # KEYWORD_MAP / word-boundary scan) and template.modular_n > 0 (parsed
        # from "Modular N" in oracle text). Works for all modular cards — no card
        # names involved.  "Modular—Sunburst" has modular_n == 0 and is skipped.
        if Keyword.MODULAR in template.keywords and template.modular_n > 0:
            card.add_plus_counters(template.modular_n, game)
            game.log.append(
                f"T{game.display_turn} P{controller+1}: "
                f"{template.name} enters with {template.modular_n} "
                f"+1/+1 counter(s) (modular)"
            )

        # Static team keyword anthem ("Creatures you control have trample"):
        # register a continuous lord effect granting the parsed keywords to the
        # controller's creatures (CR 611). Typed-field gated
        # (parse_team_keyword_grant), no card names. The continuous-effects
        # manager re-derives it each recalculate() (so later-entering creatures
        # are covered) and retracts it when the source leaves the battlefield.
        # Colour-conditional anthems (Scion of Draco) parse to None and keep
        # their bespoke handler.
        _tkg = getattr(template, 'team_keyword_grant', None)
        if _tkg and _tkg.get('keywords'):
            from .cards import Keyword as _KW, _KEYWORD_BY_VALUE
            from .continuous_effects import create_lord_effect
            _kws = {_KEYWORD_BY_VALUE[v] for v in _tkg['keywords']
                    if v in _KEYWORD_BY_VALUE}
            _others = _tkg.get('others_only', False)
            _src_id = card.instance_id

            def _team_affected(g, c, _ctl=controller, _sid=_src_id,
                               _oth=_others):
                if not (c.controller == _ctl and c.template.is_creature):
                    return False
                return not (_oth and c.instance_id == _sid)

            for effect in create_lord_effect(
                    source_id=_src_id, source_name=template.name,
                    affected_fn=_team_affected, power_bonus=0, toughness_bonus=0,
                    keyword_grants=_kws,
                    description="grants " + ", ".join(sorted(k.value for k in _kws))
                                + " to your creatures"):
                game.continuous_effects.register(effect)
            game.continuous_effects.recalculate(game)

        # Energy a permanent's text gives is given by the ability that
        # prints it, as that ability resolves (unit EN, CR 122.1): an enter
        # trigger's through the enter carrier, never as the permanent enters
        # whatever ability printed it.

        # Torpor Orb: suppress creature ETB abilities
        torpor_active = any(
            "torpor_orb_active" in c.instance_tags
            for p in game.players for c in p.battlefield
        )
        # effective_card_types (not template.card_types) so a
        # transformed creature-backed permanent is correctly seen as
        # a creature for this suppression check, not its front face's
        # type.
        is_creature = CardType.CREATURE in card.effective_card_types

        # Doorkeeper Thrull static: "Artifacts and creatures entering the
        # battlefield don't cause abilities to trigger." Generic oracle
        # check (no card name) — triggers when any permanent on the board
        # has that static clause.
        is_artifact = CardType.ARTIFACT in card.effective_card_types
        doorkeeper_active = False
        if is_creature or is_artifact:
            for p in game.players:
                for perm in p.battlefield:
                    if perm.instance_id == card.instance_id:
                        continue
                    perm_oracle = (perm.template.oracle_text or '').lower()
                    if ("artifacts and creatures entering "
                            "don't cause abilities to trigger") in perm_oracle \
                            or "creatures entering the battlefield don't cause abilities to trigger" in perm_oracle:
                        doorkeeper_active = True
                        break
                if doorkeeper_active:
                    break

        if torpor_active and is_creature:
            game.log.append(f"T{game.display_turn}: {template.name} ETB suppressed by Torpor Orb")
        elif doorkeeper_active:
            game.log.append(f"T{game.display_turn}: {template.name} ETB suppressed by Doorkeeper Thrull")
        else:
            # Dispatch to card effect registry for card-specific ETB logic.
            #
            # Skipped entirely when `card.is_transformed`: EFFECT_REGISTRY
            # keys handlers on the literal card name, which is identical
            # for both faces of a DFC (e.g. "Fable of the Mirror-Breaker
            # // Reflection of Kiki-Jiki") — there is no way to register
            # a handler specific to one face. A transform-via-exile-
            # return (Fable Ch.III) genuinely re-enters the battlefield,
            # but what "enters" is the BACK face; firing the FRONT
            # face's own registered ETB handler (Fable's "create a
            # Goblin token") on that re-entry is a category error — the
            # handler describes the front face's printed text, not
            # what's now on the battlefield. Same reasoning for the
            # generic oracle-derived fallback below, which reads
            # `template.oracle_text` (also front-face). No card in the
            # current pool has a back-face-specific ETB effect that
            # would need to fire here; if one is added, it needs its
            # own dispatch keyed on back-face identity, not this path.
            #
            # Timing-scoped (not name-scoped) when it DOES run: a card
            # whose only registration is for an unrelated timing
            # (SPELL_RESOLVE, ATTACK, DIES, END_STEP) must still reach
            # the generic oracle-derived ETB resolver below. Mirrors
            # the correct pattern already used in
            # zone_transfer._fire_etb_triggers.
            has_specific_handler = False
            oracle_resolver_fired = False
            if not card.is_transformed:
                has_specific_handler = EFFECT_REGISTRY.has_handler(
                    template.name, EffectTiming.ETB)
                # CR 702.21a: the targeted ETB trigger is an ability an
                # opponent's ward can counter. Its targets ride on this
                # (permanent) spell's item, which the spell-level ward
                # check skips — so the trigger meets ward here.
                _etb_targets = (item.targets if item else None) or []
                _etb_survives, _etb_paid = True, set()
                if has_specific_handler and _etb_targets:
                    from . import optional_costs as _oc
                    _etb_survives, _etb_paid = _oc.ward_gate(
                        game, card, controller, _etb_targets,
                        what=f"{template.name}'s ETB ability")
                    ResolutionManager._audit_ward_paid(
                        game, card, controller, _etb_targets, _etb_paid,
                        countered=not _etb_survives)
                if _etb_survives:
                    EFFECT_REGISTRY.execute(
                        template.name, EffectTiming.ETB, game, card, controller,
                        targets=(item.targets if item else None),
                        item=item,
                    )

                # Generic oracle-text-based ETB resolution for cards WITHOUT specific handlers
                if not has_specific_handler:
                    from .oracle_resolver import resolve_etb_from_oracle
                    oracle_resolver_fired = resolve_etb_from_oracle(game, card, controller)

            # Generic ETB triggers
            game.trigger_etb(card, controller)

            # Silent-miss detection (parallel to the spell path): when no
            # layer claims the ETB AND the card has no parsed ETB ability
            # AND the oracle declares a SELF ETB trigger
            # ("when/whenever/as <card-name> enters"), the ETB resolved to
            # a no-op. The predicate intentionally requires the card's own
            # name right before "enters" so "whenever ANOTHER X enters"
            # static-watcher triggers (Amulet of Vigor, Eldrazi Mimic,
            # Risen Reef shape) don't false-positive.
            if not has_specific_handler and not oracle_resolver_fired:
                from .cards import AbilityType
                has_etb_ability = any(
                    a.ability_type == AbilityType.ETB
                    for a in template.abilities
                )
                if not has_etb_ability:
                    oracle_lc = (template.oracle_text or '').lower()
                    name_lc = template.name.lower()
                    if re.search(
                        rf'\b(?:when|whenever|as)\s+{re.escape(name_lc)}\s+enters\b',
                        oracle_lc,
                    ):
                        from .effect_diagnostics import record_unhandled_effect
                        record_unhandled_effect(template.name, "etb")

    # ─── STORM ───────────────────────────────────────────────────


    @staticmethod
    def _resolve_living_end(game: "GameState", controller: int):
        """Living End: exile all creatures from battlefield, return all from graveyard."""
        game.log.append(f"T{game.display_turn}: Living End resolves!")

        # Grafdigger's Cage and functional reprints: creatures can't
        # enter the battlefield from graveyards. We still perform the
        # battlefield exile (Cage gates entry-from-GY only, not
        # leaves-battlefield), but skip the graveyard-return portion
        # entirely. Oracle-driven detection so any hate card with the
        # same clause is handled without a name check.
        hate_card = game._gy_reanimation_hate_source()

        # CR 608.2 / 614: Living End resolves as a SINGLE event. Exile ALL
        # creatures from BOTH battlefields, then return ALL creatures from
        # BOTH graveyards, and only THEN put the returned creatures' ETB
        # triggers on the stack. A returned creature's ETB (Solitude, Grief,
        # ...) must see the FINISHED board — every original already exiled,
        # every graveyard creature already returned — not a half-resolved
        # one where the other player's originals are still present and look
        # like legal targets. The old per-player exile/return/fire-ETB loop
        # fired P0's ETBs while P1's originals were still on the battlefield.

        # Phase 1: exile every creature on both battlefields -- a creature on
        # the face it shows (CR 712.8e): a back face that is no creature
        # stays.
        for p_idx in range(2):
            player = game.players[p_idx]
            for creature in [c for c in player.battlefield
                             if c.effective_is_creature]:
                game.zone_mgr.move_card(
                    game, creature, "battlefield", "exile", cause="living end")

        if hate_card is not None:
            # Grafdigger's Cage: creatures can't enter from graveyards; the
            # exile above still happened, but the return is prevented.
            for p_idx in range(2):
                gy_creatures = [c for c in game.players[p_idx].graveyard
                                if c.template.is_creature]
                if gy_creatures:
                    game.log.append(
                        f"T{game.display_turn}: {hate_card.name} prevents "
                        f"{len(gy_creatures)} creature(s) from returning "
                        f"to the battlefield for P{p_idx+1} "
                        f"(cards stay in graveyard).")
        else:
            # Phase 2: return every graveyard creature to the battlefield
            # (physical entry only — ETBs are deferred to phase 3). CR 614
            # simultaneity: bulk-remove from each GY before entering, so an
            # ETB that later mutates a graveyard can't desync a live list.
            returned = []  # (creature, p_idx), in turn order
            for p_idx in range(2):
                player = game.players[p_idx]
                gy_creatures = [c for c in player.graveyard
                                if c.template.is_creature]
                to_return = set(map(id, gy_creatures))
                player.graveyard[:] = [c for c in player.graveyard
                                       if id(c) not in to_return]
                for creature in gy_creatures:
                    creature.controller = p_idx
                    creature.enter_battlefield()
                    player.battlefield.append(creature)
                    returned.append((creature, p_idx))
                    game.log.append(f"T{game.display_turn}: Living End returns "
                                    f"{creature.name} for P{p_idx+1}")

            # Phase 3: now that every creature is exiled and every returnee
            # is on the battlefield, fire the returned creatures' ETBs.
            for creature, p_idx in returned:
                if creature.zone == "battlefield":
                    game._handle_permanent_etb(creature, p_idx)

        # Mark the controller's next combat as aggressive. Living End resets the
        # board in our favour; the AI should swing all-in even with blockers back
        # because the opponent has no creatures and any incremental damage is
        # close to lethal.
        #
        # Set to 2 (not 1): the first decrement happens in end_combat on the
        # turn Living End resolves, but the returned creatures have summoning
        # sickness on that turn and can't attack anyway. We need the flag to
        # SURVIVE that wasted decrement so the NEXT turn's combat sees it.
        game.players[controller].aggression_boost_turns = max(
            getattr(game.players[controller], 'aggression_boost_turns', 0), 2
        )

        # Sustained post-combo push: GoalEngine stays in PUSH_DAMAGE for
        # the next 3 turns. Opponent has no board; any incremental damage
        # is worth vastly more than the usual curve-out / deploy-engine
        # fill-in plays. Decremented each upkeep.
        game.players[controller].post_combo_push_turns = max(
            getattr(game.players[controller], 'post_combo_push_turns', 0), 3
        )

        # Signal the AI's GoalEngine to advance past CURVE_OUT / DEPLOY_ENGINE
        # into PUSH_DAMAGE on the next main-phase entry. Without this the
        # cascade deck keeps casting tutors / ritual fodder instead of
        # closing the game with the board it just produced. Consumed once
        # by ev_player._execute_main_phase.
        if not hasattr(game, '_pending_goal_advance'):
            game._pending_goal_advance = {}
        game._pending_goal_advance[controller] = 'post_combo_aggression'

    # ─── REANIMATION ─────────────────────────────────────────────


    @staticmethod
    def _audit_ritual_from_rules_text(game: "GameState", card) -> None:
        """CR 207.2, restated from the spell's typed instructions (the
        effect grammar types rules text, never reminder text): a spell that
        resolves as a ritual has an instruction that adds mana -- typed, or
        one the grammar left untyped whose own text adds it. Observation
        only."""
        from . import rules_audit
        if not rules_audit.enabled():
            return
        from .effect_spec import Verb, iter_specs
        adds = any(s.verb is Verb.ADD_MANA
                   or (s.verb is Verb.UNMODELLED
                       and re.search(r"\badd\b", s.raw or ""))
                   for h in card.template.effects.walk(include_sub=False)
                   for s in iter_specs(h.specs))
        rules_audit.check(
            "207.2/ritual_from_rules_text", adds,
            f"{card.name} resolved as a ritual its rules text does not print",
            game=game)

    @staticmethod
    def _audit_copy_resolves_on_its_own(game: "GameState", item) -> None:
        """CR 707.10, 117.3b, 704.3, restated from the stack object: a copy
        of a spell is a stack object of its own, so when its effect is
        performed the object resolving is the copy itself, never another
        spell or ability performing it. Observation only."""
        from . import rules_audit
        if not rules_audit.enabled() \
                or not getattr(item.source, '_is_spell_copy', False):
            return
        rules_audit.check(
            "707.10/copy_resolves_on_its_own",
            getattr(game, '_resolving_item', None) is item,
            f"a copy of {item.source.name} performed while "
            f"{getattr(getattr(game, '_resolving_item', None), 'description', None)!r}"
            f" resolves", game=game)

    @staticmethod
    def _execute_spell_effects(game: "GameState", item: StackItem):
        """Execute the effects of an instant/sorcery spell."""
        ResolutionManager._audit_copy_resolves_on_its_own(game, item)
        card = item.source
        controller = item.controller
        opponent = 1 - controller
        name = card.name

        # Rituals: add mana to pool (oracle-derived from template)
        ritual_data = card.template.ritual_mana
        if ritual_data:
            ResolutionManager._audit_ritual_from_rules_text(game, card)
            color, amount = ritual_data
            if color == "any":
                game.players[controller].mana_pool.add("R", 2)
                # Manamorphose draws a card
                if 'cantrip' in card.template.tags:
                    game.draw_cards(controller, 1)
            else:
                game.players[controller].mana_pool.add(color, amount)
            game.log.append(f"T{game.display_turn} P{controller+1}: "
                            f"{name} adds {amount} {color} mana")

            # Splice: add mana from spliced card effects
            for spliced_tmpl in item.spliced:
                splice_ritual = spliced_tmpl.ritual_mana
                if splice_ritual:
                    sc, sa = splice_ritual
                    if sc == "any":
                        game.players[controller].mana_pool.add("R", 2)
                    else:
                        game.players[controller].mana_pool.add(sc, sa)
                    game.log.append(f"T{game.display_turn} P{controller+1}: "
                                    f"  Spliced {spliced_tmpl.name} adds {sa} {sc} mana")
            return

        # ── Modal spells (CR 700.2) ──
        # A spell whose controller chose its modes performs exactly those,
        # in printed order, each off its own clause with its own typed
        # shapes (`CardTemplate.modes[i]`; the synthesized per-mode ability
        # description drops a mode's type and mana-value bounds). The modes
        # were chosen as the spell was cast (CR 601.2b, `modal_spell.
        # choose_modes`); an item no cast recorded a choice for is chosen
        # for now, by the same owner.
        from . import modal_spell
        if modal_spell.in_scope(card.template):
            chosen = item.modes_chosen
            if chosen is None:
                chosen = modal_spell.choose_modes(
                    game, card, controller, item.targets, item.x_value)
            players = item.mode_players
            if players is None:
                players = modal_spell.choose_mode_players(
                    game, card, controller, chosen, item.x_value)
            modal_spell.audit_chosen(game, card, chosen, item.targets,
                                     players)
            modal_spell.perform_chosen(game, card, controller, item.targets,
                                       chosen, x_value=item.x_value,
                                       mode_players=players)
            return

        # Dispatch to card effect registry
        # Snapshot opponent state before resolution to auto-generate target log
        _opp = game.players[1 - controller]
        _pre_life = _opp.life
        _pre_creatures = {c.instance_id: (c.name, c.toughness) for c in _opp.creatures}
        _pre_hand = len(_opp.hand)
        _pre_log_len = len(game.log)
        if EFFECT_REGISTRY.execute(
            name, EffectTiming.SPELL_RESOLVE, game, card, controller,
            targets=item.targets, item=item
        ):
            # Auto-generate target summary if no specific log was written
            # (check if last log entry already describes this spell's effect)
            # Check if handler wrote a meaningful log naming the spell
            _handler_logs = game.log[_pre_log_len:]
            _spell_logged = any(name in l for l in _handler_logs)
            _already_logged = _spell_logged
            if not _already_logged:
                effects = []
                # Creature deaths (prefer over face damage — spell targeted creature)
                killed = [cname for iid, (cname, _) in _pre_creatures.items()
                          if not any(c.instance_id == iid for c in _opp.creatures)]
                if killed:
                    effects.append(f"kills {', '.join(killed)}")
                elif _opp.life < _pre_life:
                    # Only log face damage if no creature died (not a creature spell)
                    effects.append(f"{_pre_life - _opp.life} damage → life {_opp.life}")
                # Discard
                if len(_opp.hand) < _pre_hand:
                    effects.append(f"opponent discards {_pre_hand - len(_opp.hand)}")
                if effects:
                    game.log.append(f"T{game.display_turn} P{controller+1}: "
                                    f"{name} → {', '.join(effects)}")
            return  # Registry handled it

        # ── Oracle-driven spell resolver (Phase I migration target) ──
        # When no EFFECT_REGISTRY handler claimed the spell, parse oracle
        # text for generic patterns (draw, discard, etc.). Returns True
        # when an effect fires, in which case the legacy ability-parser
        # below is skipped.
        #
        # Counterspells skip this resolver entirely and always fall
        # through to the generic per-ability loop below. Reason: this
        # resolver's pattern matches (e.g. "draw N cards") test the
        # WHOLE oracle string, not a single clause — on a multi-clause
        # counterspell (Cryptic Command's "Draw a card." mode; Censor/
        # Confirm Suspicions/Exclude's "Draw a card. Counter target
        # ... spell." template) it fires the draw and returns True,
        # never reaching the counter effect at all. The per-ability
        # loop below processes each synthesized ability independently
        # (draw AND counter both fire), so it is the only path that
        # gets a multi-ability counterspell's counter effect to run.
        from .oracle_resolver import resolve_spell_from_oracle
        if not getattr(card.template, 'is_counterspell', False):
            if resolve_spell_from_oracle(game, card, controller, item.targets,
                                         x_value=item.x_value):
                return

        # ── Generic fallback: parse abilities from oracle text ──
        # All named card effects are now handled by EFFECT_REGISTRY (card_effects.py).
        # Legacy named-card blocks have been removed (Phase 2D migration).
        # Only the generic ability parser below remains as a last resort.
        # (Legacy named-card blocks deleted — all handled by EFFECT_REGISTRY)

        # ── Generic effect handling ──
        effects = []
        for ability in card.template.abilities:
            if ability.description:
                effects.append(ability)

        # Silent-miss detection: reaching here means neither the
        # EFFECT_REGISTRY handler nor resolve_spell_from_oracle claimed
        # this instant/sorcery. Track whether the legacy parser below
        # recognises a verb; if nothing does, the spell resolved to a
        # no-op and is recorded for the unhandled-effect diagnostic.
        matched_any = False

        for ability in effects:
            desc = ability.description.lower()

            if ("damage" in desc or "destroy" in desc or "exile" in desc
                    or "counter" in desc or "draw" in desc
                    or ("gain" in desc and "life" in desc)
                    or ("return" in desc and "hand" in desc)
                    or ("search" in desc and "library" in desc and "land" in desc)
                    or "discard" in desc
                    or ("create" in desc and "token" in desc)):
                matched_any = True

            if "damage" in desc:
                from .damage import deal_damage
                amount = 0
                for word in desc.split():
                    try:
                        amount = int(word)
                        break
                    except ValueError:
                        continue

                if item.targets:
                    from .target_solver import player_index_for_target
                    for tid in item.targets:
                        _pidx = player_index_for_target(game, controller, tid)
                        if _pidx is not None:
                            # A player sentinel — route to player damage.
                            deal_damage(item.source, game.players[_pidx], amount)
                            continue
                        target = game.get_card_by_id(tid)
                        if (target and target.zone == "battlefield"
                                and (target.template.is_creature
                                     or CardType.PLANESWALKER in target.template.card_types)):
                            deal_damage(item.source, target, amount)
                elif ("all_creatures" in desc or "each creature" in desc
                      or "all creatures" in desc):
                    # Symmetric damage sweep (Pyroclasm / Anger of the Gods /
                    # Sweltering Suns / Kozilek's Return): N damage to every
                    # creature on both battlefields — and planeswalkers too
                    # when the clause names them. It deals nothing to players;
                    # without this case it fell through to the face fallback.
                    also_pw = "planeswalker" in desc
                    for _pl in game.players:
                        for _perm in list(_pl.battlefield):
                            if (_perm.template.is_creature
                                    or (also_pw and CardType.PLANESWALKER
                                        in _perm.template.card_types)):
                                deal_damage(item.source, _perm, amount)
                elif "each opponent" in desc or "player" in desc:
                    deal_damage(item.source, game.players[opponent], amount)
                elif amount > 0:
                    deal_damage(item.source, game.players[opponent], amount)

            elif "destroy" in desc:
                if "all" in desc:
                    for p in game.players:
                        creatures_to_destroy = [c for c in p.creatures
                                                if Keyword.INDESTRUCTIBLE not in c.keywords]
                        for creature in creatures_to_destroy:
                            game._creature_dies(creature)
                elif item.targets:
                    for tid in item.targets:
                        target = game.get_card_by_id(tid)
                        if target and target.zone == "battlefield":
                            if Keyword.INDESTRUCTIBLE not in target.keywords:
                                game._permanent_destroyed(target)

            elif "exile" in desc:
                if "all" in desc:
                    for p in game.players:
                        to_exile = [c for c in p.battlefield
                                    if not c.template.is_land]
                        for c in to_exile:
                            game._exile_permanent(c)
                elif item.targets:
                    for tid in item.targets:
                        target = game.get_card_by_id(tid)
                        if target and target.zone == "battlefield":
                            game._exile_permanent(target)

            elif (getattr(card.template, 'is_counterspell', False)
                  and desc.startswith('counter target')):
                # Gated on the structured `is_counterspell` flag
                # (populated at load time from the same parsed effect
                # the "Counter target ..." ability description was
                # built from) PLUS this specific ability's synthesized
                # description, not a raw oracle-text substring match —
                # a raw-text `"counter" in desc` check collides with
                # unrelated "counter" mentions ("+1/+1 counter",
                # "charge counter") elsewhere on the same card, and a
                # template-only flag (with no per-ability scoping)
                # would re-fire on every OTHER ability of a multi-
                # ability counterspell (58 Modern-legal counterspells —
                # Cryptic Command, Absorb, Censor, ... — carry a
                # second ability, e.g. "Draw 1 card(s)", alongside the
                # counter effect; only the counter ability's own
                # iteration should enter this branch).
                #
                # Validate counterspell targeting restrictions via the
                # structured `counter_target_kind` field, for the same
                # substring-collision reason as above.
                target_kind = getattr(card.template, 'counter_target_kind', '')
                # "Counter target spell": a spell item, never a triggered
                # ability that shares its card (a cast trigger above it).
                target_item = None
                if item.targets:
                    for tid in item.targets:
                        target_item = game.stack.spell_item(tid)
                        if target_item is not None:
                            break
                else:
                    target_item = game.stack.top_spell
                target_template = (target_item.source.template
                                   if target_item is not None else None)

                # Noncreature-only counters can't hit creatures
                if target_template and target_kind == 'noncreature_spell' and target_template.is_creature:
                    game.log.append(f"T{game.display_turn}: {card.name} fizzles (can't counter creature)")
                elif target_template and target_kind == 'instant_or_sorcery_spell' and not (target_template.is_instant or target_template.is_sorcery):
                    game.log.append(f"T{game.display_turn}: {card.name} fizzles (wrong target type)")
                elif target_item is not None and \
                        not _rules_query.can_be_countered(game, target_item):
                    # CR 101.2: "can't be countered" beats the counter; a
                    # tax is not even offered.
                    game.log.append(
                        f"T{game.display_turn}: {target_item.source.name} "
                        f"can't be countered")
                elif target_item is not None:
                    stack_item = target_item
                    countered_card = stack_item.source
                    # CR 601.2b: the tax is 0 (a HARD counter) when the
                    # counter's printed upgrade condition holds for its
                    # controller — Stubborn Denial's Ferocious clause makes
                    # it unconditional with a 4-power creature. One shared
                    # predicate so the engine and the AI agree.
                    from .optional_costs import (offer_counter_tax,
                                                 effective_counter_tax)
                    tax_amount = effective_counter_tax(game, controller,
                                                       card.template)
                    # Rules audit (CR 601.2b), restated independently of
                    # the helper: a printed creature-power upgrade whose
                    # condition holds makes the tax 0 (a hard counter).
                    from .rules_audit import check as _audit_check
                    _cond = getattr(card.template, 'counter_upgrade_condition', None)
                    if _cond and 'creature_power_at_least' in _cond:
                        _n = _cond['creature_power_at_least']
                        _met = any((c.power or 0) >= _n
                                   for c in game.players[controller].creatures)
                        _audit_check(
                            "601.2b/counter_upgrade",
                            (not _met) or tax_amount == 0,
                            f"{card.name}: a {_n}-power creature is controlled "
                            f"but the tax is {tax_amount}, not a hard counter",
                            game=game)
                    paid = False
                    if tax_amount > 0:
                        paid = offer_counter_tax(game, card, countered_card)
                    if paid:
                        game.log.append(
                            f"T{game.display_turn}: {countered_card.name}'s "
                            f"controller pays {tax_amount} — not countered "
                            f"by {card.name}")
                    else:
                        game.stack.remove(stack_item)
                        ResolutionManager._move_countered_stack_item(
                            game, stack_item, countered_card)
                        game.log.append(
                            f"T{game.display_turn}: {countered_card.name} is countered")

            elif "draw" in desc:
                amount = 1
                for word in desc.split():
                    try:
                        amount = int(word)
                        break
                    except ValueError:
                        continue
                game.draw_cards(controller, amount)

            elif "gain" in desc and "life" in desc:
                amount = 0
                for word in desc.split():
                    try:
                        amount = int(word)
                        break
                    except ValueError:
                        continue
                game.gain_life(controller, amount, "ability")

            elif "return" in desc and "hand" in desc:
                if item.targets:
                    for tid in item.targets:
                        target = game.get_card_by_id(tid)
                        if target and target.zone == "battlefield":
                            game._bounce_permanent(target)

            elif "search" in desc and "library" in desc and "land" in desc:
                player = game.players[controller]
                for i, card_in_lib in enumerate(player.library):
                    if card_in_lib.template.is_land:
                        land = player.library.pop(i)
                        land.controller = controller
                        land.enter_battlefield()
                        land.tapped = True  # owner-proxy-allow: a land that enters tapped, not a payment
                        player.battlefield.append(land)
                        break

            elif "discard" in desc:
                amount = 1
                for word in desc.split():
                    try:
                        amount = int(word)
                        break
                    except ValueError:
                        continue
                target_player = opponent if "opponent" in desc else controller
                game._force_discard(target_player, amount)

            elif "create" in desc and "token" in desc:
                # Try to parse token from description
                import re
                token_match = re.search(r'create\s+(?:a|(\d+))\s+(\d+)/(\d+)', desc)
                if token_match:
                    count = int(token_match.group(1) or 1)
                    p = int(token_match.group(2))
                    t = int(token_match.group(3))
                    game.create_token(controller, "creature", count, p, t)

        # An instant/sorcery that reached the legacy parser and matched
        # no verb resolved to a no-op — record it so the silent miss is
        # observable. Rituals (handled above) and registry/oracle hits
        # never reach here.
        if not matched_any and (card.template.oracle_text or '').strip():
            from .effect_diagnostics import record_unhandled_effect
            record_unhandled_effect(card.name, "spell")

    # ─── BLINK ───────────────────────────────────────────────────


    @staticmethod
    def _blink_permanent(game: "GameState", card: CardInstance, controller: int):
        """Exile a permanent and return it to the battlefield immediately.

        Zone bookkeeping (battlefield → exile → battlefield) is handled by
        ``zone_mgr._blink_zone_transition``, which lives inside the zone-
        transfer funnel (excluded from the zone-mutation ratchet). The caller
        is responsible for ETB effects via ``_handle_permanent_etb``.
        """
        game.zone_mgr._blink_zone_transition(game, card, controller)
        game._handle_permanent_etb(card, controller)
        game.log.append(f"T{game.display_turn}: Blink {card.name}")

    # ─── ZONE CHANGES ────────────────────────────────────────────


