"""The effect dispatcher's executors and condition evaluators, by family.

Design doc: docs/design/2026-09-29_clause_and_trigger_grammar.md, sections 11
and 14. `engine/effect_resolver.py` imports this module last, which registers
each family into its tables.

An executor binds one typed EffectSpec at resolution and performs it through
the owner that already exists -- damage through `engine.damage.deal_damage`
(for a chosen target, through `oracle_resolver.resolve_damage_to_chosen_target`,
the owner of "deal N damage to the chosen target"), life loss through
`engine.damage.lose_life`, life gain through `GameState.gain_life`. It never
writes game state itself, never reads oracle text, and adds no log line of
its own: logging is the owner's.

Every executor and evaluator declares the shapes it binds (`supports`), and
`can_execute` refuses any other shape -- an amount, recipient, source or
predicate nothing here evaluates -- so the carrier keeps its legacy apply
(fail closed, A37).

Family `damage` (E1): DAMAGE to the one creature, planeswalker or player
chosen for a slot, LOSE_LIFE and GAIN_LIFE by acting players, and the STATE
conditions printed upgrades read. A chosen target is re-checked on
resolution (CR 608.2b): an illegal one is not affected and its damage is
never redirected; a slot no target was chosen for reaches the owner unbound
and the owner's own rule decides (A36).

Family `card_flow` (unit E, enter triggers): SURVEIL through
`GameState.surveil`, and MOVE from the controller's graveyard to its hand
through the zone funnel (`ZoneManager.move_card`). A MOVE slot no target was
chosen for is the controller's pick out of the legal cards the legality
owner enumerates (`target_solver.enumerate_legal_targets`), asked through
`callbacks.choose_cards` (A35): the executor validates the answer and never
scores. Unit I (impulse draw): EXILE of the top N cards of the controller's
library through the zone funnel, and the CONTINUOUS PERMIT "you may play
those cards <duration>" through the one rule-effect store
(`continuous_effects.register_effect`, read by `rules_query.play_permitted`).

Family `tokens_counters` (unit D): KEYWORD_ACTION "amass <subtype> N" through
the one amass owner, `GameState.amass` (CR 701.47a).

Unit GX: EXILE of the cards chosen in a graveyard ("exile target card from
a graveyard", CR 701.13a) through the zone funnel, re-checked on
resolution (CR 608.2b), in the card-flow family and beside a token or
counter instruction in that family; a GAIN_LIFE rides beside it in
card-flow; and the OBJECT condition "if it was a <type> card" over the
card it moved, with its "otherwise" branch (CR 608.2c).
"""
from __future__ import annotations

import dataclasses
import itertools
from typing import Any, Tuple

from . import effect_conditions as conditions
from .cards import CardType, Keyword
from .effect_resolver import (CONDITION_EVALUATORS, EXECUTOR_DESCRIPTIONS,
                              EXECUTOR_FILTER_KEYS, EXECUTORS, Handle,
                              Outcome, Resolution, event_player, handle_of,
                              is_event_player, names_target_player,
                              target_players)
from .effect_model import (DurationKind, Modification, ModKind, Selector,
                           SelectorKind)
from .effect_spec import (Amount, AmountKind, CardFilter, Chooser, CounterSpec,
                          Condition, ConditionKind, Destination, EffectSpec,
                          KeywordAction, Ref, RefKind, RefPart, TokenSpec,
                          Verb)
from .permanent_effects import PREDEFINED_TOKEN_KINDS, audit_token_instruction

FAMILY_DAMAGE = "damage"
FAMILY_CARD_FLOW = "card_flow"
FAMILY_TOKENS_COUNTERS = "tokens_counters"
FAMILY_EDICT = "edict"
FAMILY_REMOVAL = "removal"
# The cast-trigger carrier's family (unit CT, `effect_carrier.
# dispatch_cast_triggers`): what a permanent's "whenever <player> casts a
# <kind> spell" ability performs.
FAMILY_CAST_TRIGGER = "cast_trigger"
# The beginning-of-step carrier's family (unit BT, `effect_carrier.
# dispatch_step_triggers`): what a permanent's "at the beginning of <step>"
# ability performs.
FAMILY_STEP_TRIGGER = "step_trigger"
# The attack carrier's family (unit AK, `effect_carrier.
# dispatch_attack_triggers`): what a permanent's typed attack ability
# performs.
FAMILY_ATTACK_TRIGGER = "attack_trigger"
# The zone-change carrier's family (unit GY, `effect_carrier.
# dispatch_zone_change_triggers`): what a permanent's ability that triggers
# on cards being put into or leaving a graveyard, or put into exile, performs.
FAMILY_ZONE_CHANGE_TRIGGER = "zone_change_trigger"
# The enter carrier's linked-exile family (unit XL, `effect_carrier.
# dispatch_etb`): an enter trigger that exiles a target permanent until its
# source leaves the battlefield (CR 610.3), with the trigger body beside it
# -- less the instructions whose executors run in named families only (a
# discard, a characteristic change, a sacrifice), which wait on their own
# harness proof.
FAMILY_ENTER_EXILE = "enter_exile"

# The verbs a typed trigger's body runs (units AK, CT.2, XL, EN).
_TRIGGER_BODY_VERBS = frozenset({Verb.DAMAGE, Verb.LOSE_LIFE, Verb.GAIN_LIFE,
                                 Verb.DRAW, Verb.DISCARD, Verb.CREATE_TOKEN,
                                 Verb.PUT_COUNTERS, Verb.MILL, Verb.SURVEIL,
                                 Verb.KEYWORD_ACTION, Verb.CONTINUOUS,
                                 Verb.EXILE, Verb.SACRIFICE,
                                 Verb.PLAYER_COUNTERS, Verb.SEARCH,
                                 Verb.MOVE, Verb.SHUFFLE,
                                 Verb.REMOVE_COUNTERS, Verb.FLIP})

# The verbs each family's executors own (the tables' contents, pinned by
# tests/test_effect_resolver_sequencing.py).
FAMILIES = {FAMILY_DAMAGE: frozenset({Verb.DAMAGE, Verb.LOSE_LIFE,
                                      Verb.GAIN_LIFE}),
            FAMILY_CARD_FLOW: frozenset({Verb.SURVEIL, Verb.MOVE, Verb.EXILE,
                                         Verb.CONTINUOUS, Verb.DRAW,
                                         Verb.MILL, Verb.CHOOSE, Verb.SEARCH,
                                         Verb.SHUFFLE, Verb.GAIN_LIFE,
                                         Verb.ADD_MANA, Verb.REVEAL}),
            FAMILY_TOKENS_COUNTERS: frozenset({Verb.KEYWORD_ACTION,
                                               Verb.CREATE_TOKEN,
                                               Verb.PUT_COUNTERS,
                                               Verb.PLAYER_COUNTERS,
                                               Verb.CONTINUOUS, Verb.EXILE}),
            FAMILY_EDICT: frozenset({Verb.SACRIFICE}),
            FAMILY_REMOVAL: frozenset({Verb.DESTROY, Verb.SEARCH, Verb.MOVE,
                                       Verb.SHUFFLE}),
            FAMILY_CAST_TRIGGER: _TRIGGER_BODY_VERBS,
            FAMILY_STEP_TRIGGER: frozenset({Verb.DAMAGE, Verb.LOSE_LIFE,
                                            Verb.GAIN_LIFE, Verb.DRAW,
                                            Verb.CREATE_TOKEN,
                                            Verb.PUT_COUNTERS, Verb.EXILE,
                                            Verb.MILL, Verb.SURVEIL,
                                            Verb.PLAYER_COUNTERS,
                                            Verb.SACRIFICE, Verb.SEARCH,
                                            Verb.MOVE, Verb.SHUFFLE,
                                            Verb.KEYWORD_ACTION,
                                            Verb.REMOVE_COUNTERS}),
            FAMILY_ATTACK_TRIGGER: _TRIGGER_BODY_VERBS,
            FAMILY_ZONE_CHANGE_TRIGGER: _TRIGGER_BODY_VERBS,
            FAMILY_ENTER_EXILE: _TRIGGER_BODY_VERBS,
            # unit LG: a payment with an "if you don't" branch (CR 118.12)
            # and a game won or lost by an effect (CR 104.2b, 104.3c) -- the
            # body of a pact's delayed upkeep trigger
            "stack_mana": frozenset({Verb.PAY, Verb.LOSE_GAME,
                                     Verb.WIN_GAME})}


# ── Binding helpers ───────────────────────────────────────────────────

def _source_object(ctx: Resolution) -> Any:
    """The object the ability's source is: the carrier's own when it passed
    one (a resolving spell is in no zone), else the Handle's object now."""
    if ctx.source_object is not None:
        return ctx.source_object
    return ctx.game.get_card_by_id(ctx.source.instance_id)


def _plain_participants(s: EffectSpec) -> bool:
    """No part of the spec these executors do not bind: no optional choice
    (none of them is valued yet: `ai.resolution_choices.
    perform_optional_effect`), no alternatives, no untargeted filter, no
    simultaneity group, no destination, payload or duration, and the
    controller chooses."""
    return (not s.optional and not s.alternatives and s.filter is None
            and s.group is None and s.dest is None and s.payload is None
            and s.duration is None and s.chooser is Chooser.CONTROLLER)


def result_count(a: Any) -> bool:
    """"That many": the number of objects an earlier instruction of the
    host produced (CR 608.2c) -- THAT_MUCH over that instruction's whole
    RESULT, read from the resolution, never from the game state."""
    r = getattr(a, "ref", None)
    return (isinstance(a, Amount) and a.kind is AmountKind.THAT_MUCH
            and a.quantity is None and a.inner is None and not a.rounding
            and not a.evenly and isinstance(r, Ref)
            and r.kind is RefKind.RESULT and r.index is not None
            and r.part is RefPart.ALL and r.n is None and r.of is None
            and not r.per_actor)


def _amount(ctx: Resolution, s: EffectSpec) -> int:
    if result_count(s.amount):
        # A35: an unperformed instruction's result is empty, so 0.
        return sum(len(v) for v in
                   (ctx.results.get(s.amount.ref.index) or {}).values())
    return conditions.amount_value(ctx.game, ctx.controller, s.amount,
                                   ctx.x_value)


# ── DAMAGE ────────────────────────────────────────────────────────────

# The target types the DAMAGE executor binds: "any target" (a creature,
# player or planeswalker, CR 115.4) and its single-type and paired forms.
_DAMAGE_SLOT_TYPES = frozenset({"any", "creature", "planeswalker", "player"})


def damages_you(s: Any) -> bool:
    """"~ deals <amount> damage to you": the recipient is "you", the
    ability's controller (CR 109.5) -- the participant leaf's PLAYER
    selector in the recipient slot, with no target."""
    subj = s.subject
    return (isinstance(subj, Selector) and subj.kind is SelectorKind.PLAYER
            and subj.player is None and subj.obj is None
            and subj.filter is None and s.ref is None and s.target is None
            and s.target_slot is None and s.actor is None)


def _damage_supported(s: EffectSpec) -> bool:
    """"~ deals <amount> damage to <one target>": the source deals it (CR
    120.1) to the one creature, planeswalker or player chosen for the slot,
    re-checked on resolution (CR 608.2b). A source sacrificed to pay the
    cost deals it as it last existed (CR 608.2h): the carrier's source
    object is that object. "~ deals <amount> damage to that player": to
    the player the trigger event names (CR 603.2). "~ deals <amount>
    damage to you": to the ability's controller (CR 109.5)."""
    if mass_damage(s):
        return True
    if s.verb is not Verb.DAMAGE or not _plain_participants(s) or s.flags:
        return False
    src = s.other
    if not (isinstance(src, Ref) and src.kind is RefKind.SELF):
        return False
    if damages_you(s):
        return conditions.amount_supported(s.amount)
    if is_event_player(s.ref):
        return (s.target is None and s.target_slot is None
                and s.subject is None and s.actor is None
                and conditions.amount_supported(s.amount))
    req = s.target
    if s.target_slot is None or s.subject is not None or s.ref is not None \
            or s.actor is not None or req is None or req.count_max != 1:
        return False
    if not req.types or not set(req.types) <= _DAMAGE_SLOT_TYPES \
            or req.zone not in ("any", "battlefield") \
            or req.supertype is not None or req.subtype is not None \
            or req.max_mana_value is not None or req.max_mana_value_is_x \
            or req.mode_group is not None:
        return False
    return conditions.amount_supported(s.amount)


# The permanents damage can be dealt to (CR 120.1).
# Battles are left out until damage to a battle is performed (CR 310.6).
_DAMAGEABLE_TYPES = frozenset({"creature", "planeswalker"})
_MASS_DAMAGE_PLAYERS = frozenset({SelectorKind.ALL_PLAYERS,
                                  SelectorKind.OPPONENTS})
_DESCRIPTION_CONTROLLERS = frozenset({"any", "you", "opponents", "not_you"})


def subject_description(subj: Any) -> Any:
    """The battlefield description a FILTER subject's entries spell
    (`CardFilter.as_tuple` read back), or None for an entry it cannot."""
    if not (isinstance(subj, Selector) and subj.kind is SelectorKind.FILTER
            and subj.filter):
        return None
    fields = {f.name for f in dataclasses.fields(CardFilter)}
    pairs = []
    for key, value in subj.filter:
        if key == "without_keyword":
            pairs.append(("without_keywords", frozenset({value})))
        elif key in fields and key not in ("zone", "raw"):
            pairs.append((key, frozenset(value) if isinstance(value, tuple)
                          and key not in ("stat_bounds", "counters")
                          else value))
        else:
            return None
    try:
        return CardFilter(zone="battlefield", **dict(pairs))
    except TypeError:
        return None


def mass_damage_description(s: Any) -> Any:
    """The description a mass damage names: the spec's own battlefield
    filter when it is the subject's (as "destroy each" reads it), else the
    subject's entries read back; None when they disagree."""
    f, subj = s.filter, s.subject
    if isinstance(f, CardFilter):
        ok = (isinstance(subj, Selector) and subj.kind is SelectorKind.FILTER
              and f.zone == "battlefield"
              and dict(subj.filter or ()) == dict(f.as_tuple()))
        return f if ok else None
    return subject_description(subj)


def mass_damage(s: Any) -> bool:
    """"~ deals <amount> damage to each <description> [and each player |
    each opponent]" (CR 120.3): to every permanent the description admits
    -- a description the description owner reads, of creatures,
    planeswalkers or battles, any player's or one side's -- and, as the
    rider of the same simultaneity group, to each player the rider names.
    No target and no choice."""
    if not (s.verb is Verb.DAMAGE and s.target is None
            and s.target_slot is None and s.ref is None and s.actor is None
            and s.dest is None and s.payload is None
            and s.duration is None and s.condition is None
            and not s.replaces and not s.optional and not s.alternatives
            and set(s.flags) <= {"gapped"}
            and s.chooser is Chooser.CONTROLLER
            and isinstance(s.other, Ref) and s.other.kind is RefKind.SELF
            and conditions.amount_supported(s.amount)):
        return False
    subj = s.subject
    if isinstance(subj, Selector) and subj.kind in _MASS_DAMAGE_PLAYERS:
        return (subj.filter is None and s.filter is None
                and s.group is not None)
    f = mass_damage_description(s)
    return (f is not None and conditions.description_supported(f)
            and bool(f.types) and f.types <= _DAMAGEABLE_TYPES
            and f.controller in _DESCRIPTION_CONTROLLERS)


def _described_controllers(game: Any, controller: int, f: Any) -> list:
    n = len(game.players)
    return {"any": list(range(n)), "you": [controller],
            "opponents": [p for p in range(n) if p != controller],
            "not_you": [p for p in range(n) if p != controller]}[f.controller]


def damaged_by_description(ctx: Resolution, f: Any, source: Any) -> list:
    """The permanents the description admits as the instruction applies
    (CR 608.2b: fixed then), in turn order."""
    return [c for p in _described_controllers(ctx.game, ctx.controller, f)
            for c in ctx.game.players[p].battlefield
            if conditions.permanent_described(c, f, source=source)]


def _mass_damage(ctx: Resolution, s: EffectSpec, amount: int,
                 source: Any) -> Outcome:
    from .oracle_resolver import deal_damage_to
    subj = s.subject
    if subj.kind in _MASS_DAMAGE_PLAYERS:
        players = [p for p in range(len(ctx.game.players))
                   if subj.kind is SelectorKind.ALL_PLAYERS
                   or p != ctx.controller]
        for p in players:
            deal_damage_to(ctx.game, source, ctx.controller, amount, p)
        return Outcome(bool(players), {ctx.controller: tuple(players)})
    f = mass_damage_description(s)
    # "Each creature and each planeswalker" names one set of objects: one
    # already dealt the damage by an earlier instruction of the same
    # simultaneity group (a creature planeswalker) is not dealt it again
    # (CR 608.2b).
    dealt = _dealt_in_group(ctx, s)
    victims = [v for v in damaged_by_description(ctx, f, source)
               if handle_of(v) not in dealt]
    before = _damage_before(ctx, f, source, dealt, s.group)
    for perm in victims:
        deal_damage_to(ctx.game, source, ctx.controller, amount, perm)
    _audit_mass_damage(ctx, f, source, amount, before)
    return Outcome(bool(victims),
                   {ctx.controller: tuple(handle_of(v) for v in victims)})


def _dealt_in_group(ctx: Resolution, s: EffectSpec) -> set:
    """The objects earlier mass damages of `s`'s simultaneity group dealt
    damage to in this resolution."""
    if s.group is None:
        return set()
    from .effect_spec import iter_specs
    out = set()
    for x in iter_specs(ctx.ability.specs):
        if x.group == s.group and x.seq < s.seq and mass_damage(x):
            for handles in (ctx.results.get(x.seq) or {}).values():
                out.update(h for h in handles if isinstance(h, Handle))
    return out


def _damage_before(ctx: Resolution, f: Any, source: Any,
                   dealt: set, group: Any = None) -> dict:
    """Observation only: for every permanent of the named sides the
    description admits and no earlier instruction of the group dealt
    damage to, its marked damage and loyalty now, read from the raw
    permanent; empty while the rules audit is off."""
    from . import rules_audit
    if not rules_audit.enabled():
        return {}
    n = len(ctx.game.players)
    sides = [p for p in range(n)
             if f.controller == "any" or (f.controller == "you"
                                          and p == ctx.controller)
             or (f.controller in ("opponents", "not_you")
                 and p != ctx.controller)]
    # The state as the group began: an object an earlier instruction of
    # the group already reached is compared with that, so a second hit
    # shows (kept on the resolution, observation only).
    by_group = getattr(ctx, "_mass_damage_first_state", None)
    if by_group is None:
        by_group = {}
        try:
            ctx._mass_damage_first_state = by_group
        except AttributeError:      # a frozen context: per instruction
            pass
    first = by_group.setdefault(group, {}) if group is not None else {}
    for p in sides:
        for c in ctx.game.players[p].battlefield:
            first.setdefault(id(c), (c.damage_marked or 0,
                                     getattr(c, "loyalty_counters", 0) or 0))
    return {id(c): (c,) + first[id(c)]
            for p in sides for c in ctx.game.players[p].battlefield
            if handle_of(c) not in dealt
            and conditions.permanent_described(c, f, source=source)}


def _audit_mass_damage(ctx: Resolution, f: Any, source: Any,
                       amount: int, before: dict) -> None:
    """CR 608.2b / 120.3, restated from what each permanent was dealt:
    every permanent the description admitted as the instruction applied
    was dealt the damage -- it left the battlefield, or its marked damage
    rose or its loyalty fell -- and none was dealt it more than once (its
    marked damage rose by at most the amount). Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    missed, twice = [], []
    for c, marked, loyalty in before.values():
        if c.zone != "battlefield":
            continue
        rose = (c.damage_marked or 0) - marked
        fell = loyalty - (getattr(c, "loyalty_counters", 0) or 0)
        if rose <= 0 and fell <= 0:
            missed.append(c.name)
        if rose > amount or fell > amount:
            twice.append(c.name)
    rules_audit.check(
        "608.2b/each_described_permanent_dealt_damage", not missed,
        f"{getattr(source, 'name', '?')} dealt no damage to {missed}",
        game=ctx.game)
    rules_audit.check(
        "608.2b/each_described_permanent_dealt_damage_once", not twice,
        f"{getattr(source, 'name', '?')} dealt damage twice to {twice}",
        game=ctx.game)


def _bind_recipient(ctx: Resolution, req: Any, source: Any, value: Any) -> Any:
    """CR 608.2b for one chosen value of a damage slot: the permanent it
    names if that is still the object chosen (its zone and battlefield
    entry, CR 400.7), may still be targeted by the source, and is still of
    a type the slot admits (its current types: CR 115.4 "any target" is a
    creature, planeswalker or player); the player it names if the slot
    admits players and the controller scope allows. Otherwise None: an
    illegal target is not affected, and nothing is redirected."""
    from .target_solver import (can_be_targeted, slot_admits_permanent,
                                slot_admits_player)
    if isinstance(value, int) and not isinstance(value, bool):
        return (value if slot_admits_player(req, value, ctx.controller)
                else None)
    if not isinstance(value, Handle):
        return None
    card = ctx.game.get_card_by_id(value.instance_id)
    if card is None or card.zone != "battlefield" or value.zone != "battlefield" \
            or card.battlefield_entry_seq != value.entry_seq:
        return None
    if not slot_admits_permanent(req, card, ctx.controller):
        return None
    if not can_be_targeted(card, source, ctx.controller):
        return None
    return card


def _audit_damage_upgrade(ctx: Resolution, source: Any, amount: int) -> None:
    """CR 608.2c, restated from the card's other parse: when the printed
    upgrade condition of a burn spell (`direct_damage_data`, the legacy
    parser's reading of the same text) holds for its controller, the
    damage dealt is the upgrade amount. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    dd = getattr(getattr(source, "template", None), "direct_damage_data",
                 None) or {}
    up = dd.get("upgrade_amount")
    if up and conditions.direct_damage_condition_met(
            ctx.game, ctx.controller, dd.get("upgrade_condition")):
        rules_audit.check(
            "608.2/damage_upgrade", amount == up,
            f"{getattr(source, 'name', '?')}: {dd.get('upgrade_condition')} "
            f"met but dealt {amount}, not {up}", game=ctx.game)


def _audit_you_is_the_controller(ctx: Resolution, source: Any,
                                 marked: int) -> None:
    """CR 109.5, restated from the source's raw damage: damage an ability
    deals "to you" is dealt to its controller, so none of it is marked on
    the permanent that is its source. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    rules_audit.check(
        "109.5/you_is_the_controller",
        getattr(source, "damage_marked", 0) == marked,
        f"{getattr(source, 'name', '?')}'s damage to 'you' marked on itself",
        ctx.game)


def execute_damage(ctx: Resolution, s: EffectSpec,
                   actors: Tuple[int, ...]) -> Outcome:
    from .oracle_resolver import deal_damage_to
    amount = _amount(ctx, s)
    source = _source_object(ctx)
    _audit_damage_upgrade(ctx, source, amount)
    if amount <= 0:                 # CR 120.8: no damage is dealt
        return Outcome(False, {})
    if mass_damage(s):              # "to each <description>" (CR 120.3)
        return _mass_damage(ctx, s, amount, source)
    if damages_you(s):              # "to you": the controller (CR 109.5)
        marked = getattr(source, "damage_marked", 0)
        deal_damage_to(ctx.game, source, ctx.controller, amount,
                       ctx.controller)
        _audit_you_is_the_controller(ctx, source, marked)
        return Outcome(True, {ctx.controller: (ctx.controller,)})
    if is_event_player(s.ref):      # "to that player" (CR 603.2)
        player = event_player(ctx, s.ref)
        if player is None:
            return Outcome(False, {})
        deal_damage_to(ctx.game, source, ctx.controller, amount, player)
        return Outcome(True, {ctx.controller: (player,)})
    slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
    if not slot:
        # A36: a slot no target was chosen for reaches the owner unbound
        # and the owner's own rule decides -- a slot that admits a player
        # goes to the opponent's face, the legacy owner's empty-list rule.
        if not set(s.target.types) & {"any", "player"}:
            return Outcome(False, {})
        face = 1 - ctx.controller
        deal_damage_to(ctx.game, source, ctx.controller, amount, face)
        return Outcome(True, {ctx.controller: (face,)})
    dealt = []
    for value in slot:
        recipient = _bind_recipient(ctx, s.target, source, value)
        if recipient is None:
            continue
        deal_damage_to(ctx.game, source, ctx.controller, amount, recipient)
        dealt.append(recipient if isinstance(recipient, int)
                     else handle_of(recipient))
    return Outcome(bool(dealt), {ctx.controller: tuple(dealt)})


execute_damage.supports = _damage_supported


# ── LOSE_LIFE / GAIN_LIFE ─────────────────────────────────────────────

def _life_supported(s: EffectSpec) -> bool:
    """"<player(s)> lose / gain <amount> life", the acting players bound by
    the dispatcher (the controller, a player set, or a chosen player). An
    "if you do" life gain sits in its named action's branch, which the
    dispatcher runs only when that action was performed (CR 608.2c): the
    flag says so and asks nothing more of this executor."""
    if s.verb not in (Verb.LOSE_LIFE, Verb.GAIN_LIFE) \
            or not _plain_participants(s) or s.flags - {"each", "if_you_do"}:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None:
        return False
    if s.target_slot is not None and not (
            isinstance(s.actor, Ref) and s.actor.kind is RefKind.TARGET
            and s.actor.index == s.target_slot):
        return False
    return conditions.amount_supported(s.amount)


def execute_lose_life(ctx: Resolution, s: EffectSpec,
                      actors: Tuple[int, ...]) -> Outcome:
    from .damage import lose_life
    amount = _amount(ctx, s)
    if amount <= 0 or not actors:
        return Outcome(False, {})
    for p in actors:                # CR 119.3: loss of life, not damage
        lose_life(ctx.game, p, amount)
    return Outcome(True, {p: (amount,) for p in actors})


def execute_gain_life(ctx: Resolution, s: EffectSpec,
                      actors: Tuple[int, ...]) -> Outcome:
    amount = _amount(ctx, s)
    if amount <= 0 or not actors:
        return Outcome(False, {})
    source = _source_object(ctx)
    for p in actors:                # CR 119.3
        ctx.game.gain_life(p, amount, getattr(source, "name", ""))
    return Outcome(True, {p: (amount,) for p in actors})


execute_lose_life.supports = _life_supported
execute_gain_life.supports = _life_supported


# ── SURVEIL (family card_flow, E3) ────────────────────────────────────

def _surveil_supported(s: EffectSpec) -> bool:
    """"Surveil <amount>": the acting players (the controller when none is
    printed) each surveil (CR 701.42) through the owner, `GameState.surveil`."""
    if s.verb is not Verb.SURVEIL or not _plain_participants(s) or s.flags:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None \
            or s.target is not None or s.target_slot is not None:
        return False
    return conditions.amount_supported(s.amount)


def execute_surveil(ctx: Resolution, s: EffectSpec,
                    actors: Tuple[int, ...]) -> Outcome:
    amount = _amount(ctx, s)
    if amount <= 0 or not actors:
        return Outcome(False, {})
    for p in actors:
        ctx.game.surveil(p, amount)
    return Outcome(True, {p: (amount,) for p in actors})


execute_surveil.supports = _surveil_supported


# ── MOVE graveyard -> hand (family card_flow, E3) ─────────────────────

# The type words `target_solver` evaluates for a card in a graveyard.
_GRAVEYARD_CARD_TYPES = frozenset({
    "card", "creature", "artifact", "enchantment", "planeswalker", "land",
    "instant", "sorcery", "permanent", "permanent_nonland"})
# The one destination this executor binds: the owner's hand, nothing else
# about it printed (no position, no tapped, no counters, no controller).
_TO_HAND = Destination(zone="hand")


def _acts_as_controller(actor: Any) -> bool:
    """No acting player printed, or "you" (a PLAYER selector the dispatcher
    binds to the controller): the controller chooses and moves."""
    return actor is None or (isinstance(actor, Selector)
                             and actor.kind is SelectorKind.PLAYER
                             and actor.filter is None)


def _move_to_hand_supported(s: EffectSpec) -> bool:
    """"[You may] return target <card> from your graveyard to your hand":
    the cards chosen for the slot, still legal on resolution (CR 608.2b),
    move from their owner's graveyard to its hand through the zone funnel
    (CR 400.7: each is a new object there). "You may" is the dispatcher's
    question (A35), asked before this runs."""
    if s.verb is not Verb.MOVE or s.flags or s.dest != _TO_HAND:
        return False
    if s.alternatives or s.filter is not None or s.group is not None \
            or s.payload is not None or s.duration is not None \
            or s.amount is not None or s.chooser is not Chooser.CONTROLLER:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None \
            or not _acts_as_controller(s.actor):
        return False
    req = s.target
    return (s.target_slot is not None and req is not None
            and req.zone == "graveyard" and req.owner_scope == "you"
            and req.count_max >= 1 and req.mode_group is None
            and not req.max_mana_value_is_x
            and bool(req.types) and set(req.types) <= _GRAVEYARD_CARD_TYPES)


def graveyard_to_hand(s: Any) -> bool:
    """"[You may] return [up to N] target <card> from your graveyard to
    your hand": the shape the MOVE executor performs for a graveyard
    return (`_move_to_hand_supported`). Public for the AI's count of the
    cards such an instruction returns (`ai.regrowth`)."""
    return _move_to_hand_supported(s)


def _legal_graveyard_cards(ctx: Resolution, req: Any, source: Any) -> list:
    """The cards the slot may name now (CR 601.2c at the choice, 608.2b on
    resolution): the legality owner's enumeration."""
    from .target_solver import enumerate_legal_targets
    return enumerate_legal_targets(ctx.game, ctx.controller, req,
                                   source=source)


def _owner_picks(ctx: Resolution, s: EffectSpec, source: Any) -> list:
    """A36 for an unbound slot: the controller picks out of the legal cards
    (`choose_cards`, A35). Only distinct members of the pool count, at most
    `count_max`; a required target (CR 601.2c, 603.3d) the answer leaves
    short is filled by the engine's default pick."""
    from .callbacks import default_card_pick
    req = s.target
    pool = _legal_graveyard_cards(ctx, req, source)
    n = min(req.count_max, len(pool))
    if n <= 0:
        return []
    picked: list = []
    for c in ctx.game.callbacks.choose_cards(ctx, s, list(pool), n) or ():
        if len(picked) < n and any(c is p for p in pool) \
                and all(c is not x for x in picked):
            picked.append(c)
    short = min(req.count_min, n) - len(picked)
    if short > 0:
        picked += default_card_pick(
            [c for c in pool if all(c is not x for x in picked)], short)
    return picked


def _bound_cards(ctx: Resolution, s: EffectSpec, source: Any,
                 slot: tuple) -> list:
    """CR 608.2b for chosen values: a card binds if it is still the object
    chosen in the graveyard (A34; graveyard identity is the Handle's known
    gap) and still a legal choice for the slot; anything else is not
    affected."""
    legal = _legal_graveyard_cards(ctx, s.target, source)
    out = []
    for value in slot:
        if not isinstance(value, Handle) or value.zone != "graveyard":
            continue
        card = ctx.game.get_card_by_id(value.instance_id)
        if card is not None and card.zone == "graveyard" \
                and any(card is c for c in legal) \
                and all(card is not x for x in out):
            out.append(card)
    return out


def execute_move_to_hand(ctx: Resolution, s: EffectSpec,
                         actors: Tuple[int, ...]) -> Outcome:
    source = _source_object(ctx)
    slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
    cards = (_bound_cards(ctx, s, source, slot) if slot
             else _owner_picks(ctx, s, source))
    cause = getattr(source, "name", "")
    moved = []
    for card in cards:
        if ctx.game.zone_mgr.move_card(ctx.game, card, "graveyard", "hand",
                                       cause=cause):
            moved.append(handle_of(card))
    return Outcome(bool(moved), {ctx.controller: tuple(moved)})


def _exiled_by_this_resolution(ctx: Resolution, card: Any) -> bool:
    """Did an earlier instruction of this resolution move `card` into
    exile? Only that object is the one "return it" names (CR 400.7)."""
    return any(isinstance(h, Handle) and h.zone == "exile"
               and h.instance_id == card.instance_id
               for per in ctx.results.values() for hs in per.values()
               for h in hs)


def _return_self_transformed(ctx: Resolution, s: EffectSpec) -> Outcome:
    """"Return ~ to the battlefield transformed under its owner's / your
    control": the card this resolution's own exile moved enters with its
    back face up as a new object, through the one return owner
    (`oracle_resolver.return_transformed`)."""
    from .oracle_resolver import return_transformed
    card = _source_object(ctx)
    if card is None or card.zone != "exile" \
            or not _exiled_by_this_resolution(ctx, card):
        return Outcome(False, {})
    controller = card.owner if s.dest.controller == "owner" \
        else ctx.controller
    if not return_transformed(ctx.game, card, controller):
        return Outcome(False, {})
    return Outcome(True, {controller: (handle_of(card),)})


def named_searcher(actor: Any) -> bool:
    """Whose library a search (and its put and shuffle) is: each player,
    you, or the controller or owner of a chosen target ("its controller",
    "that player" after "search its owner's ...")."""
    if isinstance(actor, Selector):
        return (actor.kind in (SelectorKind.ALL_PLAYERS, SelectorKind.PLAYER)
                and actor.filter is None)
    return names_target_player(actor)


def searched_to_battlefield(s: Any) -> bool:
    """"[and] put it onto the battlefield [tapped]": the card an earlier
    search of this resolution found, by the same players, under the
    searcher's control (CR 701.19a)."""
    d, r = s.dest, s.ref
    return (s.verb is Verb.MOVE and isinstance(d, Destination)
            and dataclasses.replace(d, tapped=False)
            == Destination(zone="battlefield")
            and isinstance(r, Ref) and r.kind is RefKind.RESULT
            and isinstance(r.index, int) and r.part is RefPart.ALL
            and r.n is None and r.of is None
            and s.flags <= {"may_scope"} and s.target is None
            and s.filter is None and s.amount is None and s.payload is None
            and s.duration is None and s.group is None
            and not s.alternatives and not s.optional and s.subject is None
            and s.chooser is Chooser.CONTROLLER and named_searcher(s.actor))


# The zones the instruction after a search puts what it found into (unit
# TU): the battlefield (tapped or not), the hand, the graveyard.
_SEARCHED_DEST_ZONES = frozenset({"battlefield", "hand", "graveyard"})
# CR 110.4: an instant or sorcery card is no permanent card.
_NONPERMANENT_TYPES = frozenset({CardType.INSTANT, CardType.SORCERY})


def searched_moved(s: Any) -> bool:
    """"[and] put it <onto the battlefield [tapped] | into your hand | into
    your graveyard>": the cards an earlier search of this resolution found,
    put there by their searcher (CR 701.19a, unit TU). Revealing them is
    the search's."""
    d, r = s.dest, s.ref
    return (s.verb is Verb.MOVE and isinstance(d, Destination)
            and d.zone in _SEARCHED_DEST_ZONES
            and dataclasses.replace(d, tapped=False)
            == Destination(zone=d.zone)
            and (not d.tapped or d.zone == "battlefield")
            and isinstance(r, Ref) and r.kind is RefKind.RESULT
            and isinstance(r.index, int) and r.part is RefPart.ALL
            and r.n is None and r.of is None
            and s.flags <= {"may_scope", "if_you_do"} and s.target is None
            and s.filter is None and s.amount is None and s.payload is None
            and s.duration is None and s.group is None
            and not s.alternatives and not s.optional and s.subject is None
            and s.chooser is Chooser.CONTROLLER
            and (s.actor is None or named_searcher(s.actor)))


def _put_searched(ctx: Resolution, s: EffectSpec,
                  actors: Tuple[int, ...]) -> Outcome:
    """Each searcher's found cards, still in its library, go where the
    instruction puts them (CR 701.19a): a land onto the battlefield under
    its searcher through the land-entry owner (its entry rules and enter
    abilities) with its landfall; another permanent card through the zone
    funnel with its enter abilities (CR 603.6a); a card into the hand or
    the graveyard through the zone funnel. A card no permanent can be stays
    in the library (CR 400.4a)."""
    from .land_manager import LandManager
    game = ctx.game
    produced = ctx.results.get(s.ref.index) or {}
    cause = getattr(_source_object(ctx), "name", "")
    zone = s.dest.zone
    moved = {}
    for p in actors:
        for h in produced.get(p, ()):
            if not isinstance(h, Handle) or h.zone != "library":
                continue
            card = game.get_card_by_id(h.instance_id)
            if card is None or card.zone != "library" \
                    or all(card is not c for c in game.players[p].library):
                continue
            if zone == "battlefield" and card.template.is_land:
                if not LandManager.put_land_from_library(
                        game, card, p, s.dest.tapped, cause):
                    continue
                LandManager.trigger_landfall(game, p)
            elif zone == "battlefield":
                if _NONPERMANENT_TYPES & set(card.template.card_types):
                    continue
                if not game.zone_mgr.move_card(game, card, "library",
                                               "battlefield", cause=cause,
                                               controller_override=p):
                    continue
                if s.dest.tapped:            # CR 614.1c: it enters tapped
                    card.tap()
                game._handle_permanent_etb(card, p)
            elif not game.zone_mgr.move_card(game, card, "library", zone,
                                             cause=cause):
                continue
            moved.setdefault(p, []).append(handle_of(card))
    return Outcome(bool(moved), {p: tuple(v) for p, v in moved.items()})


# "a land card from your hand": the one object group a land put from hand
# names (unit SP).
_LAND_IN_YOUR_HAND = CardFilter(zone="hand", types=frozenset({"land"}),
                                owner="you").as_tuple()


def land_from_hand(s: Any) -> bool:
    """"[You may] put a land card from your hand onto the battlefield
    [tapped]" (CR 305.4): one land of the controller's choice moves from
    their hand to the battlefield through the land-entry owner. "You may"
    is the dispatcher's question (A35), asked before this runs."""
    d, f, a = s.dest, s.filter, s.amount
    return (s.verb is Verb.MOVE and isinstance(d, Destination)
            and dataclasses.replace(d, tapped=False)
            == Destination(zone="battlefield")
            and isinstance(f, CardFilter) and f.as_tuple() == _LAND_IN_YOUR_HAND
            and (a is None or (a.kind is AmountKind.LITERAL and a.n == 1))
            and s.target is None and s.target_slot is None
            and s.ref is None and s.subject is None and s.other is None
            and s.payload is None and s.duration is None
            and s.group is None and not s.alternatives and not s.flags
            and s.chooser is Chooser.CONTROLLER
            and _acts_as_controller(s.actor))


def _put_land_from_hand(ctx: Resolution, s: EffectSpec) -> Outcome:
    """The land the controller picks (`choose_cards`, A35) out of the land
    cards in their hand enters the battlefield under them, tapped or not
    as printed, and its landfall triggers. Auditor `305.4/land_put`."""
    from .land_manager import LandManager
    player = ctx.game.players[ctx.controller]
    pool = [c for c in player.hand if c.template.is_land]
    if not pool:
        return Outcome(False, {})
    answer = ctx.game.callbacks.choose_cards(ctx, s, list(pool), 1) or ()
    picked = [c for c in answer if any(c is p for p in pool)][:1]
    if not picked:
        return Outcome(False, {})
    card = picked[0]
    played = player.lands_played_this_turn
    if not LandManager.enter_land(
            ctx.game, card, ctx.controller, "hand", s.dest.tapped,
            getattr(_source_object(ctx), "name", "")):
        return Outcome(False, {})
    # The put is audited as it happens: what the land's entry then sets
    # off (a bounce land returning itself) is a later event (CR 603.2).
    _audit_land_put(ctx, card, played)
    LandManager.land_entered(ctx.game, card, ctx.controller)
    LandManager.trigger_landfall(ctx.game, ctx.controller)
    return Outcome(True, {ctx.controller: (handle_of(card),)})


def _audit_land_put(ctx: Resolution, card: Any, played: int) -> None:
    """CR 305.4, restated from the zones and the land-drop count: the land
    put is on the battlefield under the controller, and no land drop was
    spent on it. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    player = ctx.game.players[ctx.controller]
    ok = (card.zone == "battlefield" and card.controller == ctx.controller
          and player.lands_played_this_turn == played)
    rules_audit.check("305.4/land_put", ok,
                      f"{card.name}: zone {card.zone}, lands played "
                      f"{played} -> {player.lands_played_this_turn}",
                      game=ctx.game)


# ── Outside the game (CR 400.11; unit OG) ─────────────────────────────

def outside_description(f: Any) -> bool:
    """A description of cards its player owns outside the game -- in a
    sanctioned game its sideboard (CR 400.11a, 100.4a) -- that the
    description owner reads: "a <description> card you own from outside the
    game"."""
    if not isinstance(f, CardFilter) or f.zone != "sideboard" or f.zones \
            or f.owner != "you" or f.controller != "any" or f.stat_bounds:
        return False
    return conditions.description_supported(
        dataclasses.replace(f, zone="battlefield", owner="any"))


def outside_the_game_cards(game: Any, player: int, f: CardFilter) -> list:
    """The cards `player` owns outside the game that the description
    admits, in sideboard order. Never a card in the library or any other
    zone (CR 400.11a)."""
    g = dataclasses.replace(f, zone="battlefield", owner="any")
    return [c for c in game.players[player].sideboard
            if conditions.permanent_described(c, g)]


def brings_from_outside_the_game(template: Any) -> bool:
    """Does the spell bring a card from outside the game -- its typed host
    a permission or a reveal over its controller's sideboard (CR 400.11a)?
    Such a tutor reaches the sideboard and nothing else."""
    effects = getattr(template, "effects", None)
    host = effects.spell(0) if effects is not None else None
    if host is None:
        return False
    from .effect_spec import iter_specs
    return any(outside_permit(s) or reveal_supported(s)
               for s in iter_specs(host.specs))


def reveal_supported(s: EffectSpec) -> bool:
    """"[You may] reveal a <description> card you own from outside the
    game": its controller chooses one card the description admits among the
    cards it owns outside the game; an instruction after it ("put it into
    your hand") reads the chosen card (CR 608.2c)."""
    a = s.amount
    return (s.verb is Verb.REVEAL and outside_description(s.filter)
            and isinstance(a, Amount) and a.kind is AmountKind.LITERAL
            and a.n == 1 and s.target is None and s.target_slot is None
            and s.ref is None and s.dest is None and s.payload is None
            and s.duration is None and s.group is None
            and not s.alternatives and not s.flags and s.subject is None
            and s.other is None and s.chooser is Chooser.CONTROLLER
            and _acts_as_controller(s.actor))


def execute_reveal(ctx: Resolution, s: EffectSpec,
                   actors: Tuple[int, ...]) -> Outcome:
    """The controller chooses the card (`callbacks.choose_cards`) among the
    cards it owns outside the game that the description admits; a required
    choice the answer leaves short takes the first (the callbacks
    contract). None to choose from: nothing is revealed."""
    pool = outside_the_game_cards(ctx.game, ctx.controller, s.filter)
    if not pool:
        return Outcome(False, {})
    picked = ctx.game.callbacks.choose_cards(ctx, s, pool, 1) or ()
    chosen = [c for c in pool if any(c is p for p in picked)][:1]
    if not chosen and not s.optional:
        chosen = pool[:1]
    if not chosen:
        return Outcome(False, {})
    card = chosen[0]
    _audit_brought_from_outside(ctx, card)
    ctx.game.log.append(
        f"T{ctx.game.display_turn} P{ctx.controller + 1}: reveals "
        f"{card.name} from outside the game")
    return Outcome(True, {ctx.controller: (handle_of(card),)})


execute_reveal.supports = reveal_supported


def _audit_brought_from_outside(ctx: Resolution, card: Any) -> None:
    """CR 400.11a, restated from raw fields: a card brought from outside the
    game is one its player owns in its sideboard. Observation only."""
    from .rules_audit import enabled as _on, check as _check
    if not _on():
        return
    _check("400.11a/brought_from_the_sideboard",
           card.owner == ctx.controller
           and card in ctx.game.players[ctx.controller].sideboard,
           f"{card.name} brought from outside the game by "
           f"P{ctx.controller + 1} from {card.zone} (owner P{card.owner + 1})",
           game=ctx.game)


def revealed_to_hand(s: Any) -> bool:
    """"Put it into your hand": the card an earlier reveal of this host
    brought from outside the game goes to its owner's hand (CR 400.11b)."""
    d, r = s.dest, s.ref
    return (s.verb is Verb.MOVE and isinstance(d, Destination)
            and d == Destination(zone="hand")
            and isinstance(r, Ref) and r.kind is RefKind.RESULT
            and isinstance(r.index, int) and r.part is RefPart.ALL
            and r.of is None and r.n is None
            and s.target is None and s.target_slot is None
            and s.filter is None and s.amount is None and s.payload is None
            and s.duration is None and s.group is None
            and not s.alternatives and not s.optional
            and s.flags <= {"may_scope"} and s.subject is None
            and s.chooser is Chooser.CONTROLLER)


def _put_revealed(ctx: Resolution, s: EffectSpec) -> Outcome:
    """The cards the reveal named that are still outside the game go to
    their owner's hand through the zone funnel."""
    if not _took_the_may(ctx, s):
        return Outcome(False, {})
    moved = []
    for per in (ctx.results.get(s.ref.index) or {}).values():
        for h in per:
            card = ctx.game.get_card_by_id(getattr(h, "instance_id", None))
            if card is None or card.zone != "sideboard":
                continue
            if ctx.game.zone_mgr.move_card(ctx.game, card, "sideboard",
                                           "hand", cause="from outside the game"):
                moved.append(handle_of(card))
    return Outcome(bool(moved), {ctx.controller: tuple(moved)})


def _named_result(ctx: Resolution, s: EffectSpec) -> Any:
    """The instruction of the resolving host whose result `s` names (its
    RESULT ref), or None."""
    from .effect_spec import iter_specs
    r = s.ref
    if not isinstance(r, Ref) or r.kind is not RefKind.RESULT:
        return None
    return next((x for x in iter_specs(ctx.ability.specs)
                 if x.seq == r.index), None)


def self_return_from_graveyard(s: Any) -> bool:
    """"Return ~ from your graveyard to the battlefield [tapped] / to your
    hand": the ability's own card, from the graveyard its ability is homed
    in (CR 113.6k), under the ability's controller. The spec does not say
    where the card is; the host's home zone does, so the strict trigger
    shapes admit it only for a host homed in the graveyard."""
    d = s.dest
    if not (s.verb is Verb.MOVE and _self_object(s.ref)
            and _names_only_its_ref(s) and isinstance(d, Destination)
            and d.controller == "default"):
        return False
    plain = dataclasses.replace(d, tapped=False)
    return plain == Destination(zone="battlefield") \
        or d == Destination(zone="hand")


def _return_self_from_graveyard(ctx: Resolution, s: EffectSpec) -> Outcome:
    """The source card leaves its graveyard through the zone funnel. Onto
    the battlefield, it enters under the ability's controller (CR 110.2),
    tapped if printed, and its enter effects run through the one enter owner
    (CR 603.6a). A card no longer in the graveyard is a new object, which
    the ability does not find (CR 400.7)."""
    game = ctx.game
    card = _source_object(ctx)
    if card is None or card.zone != "graveyard":
        return Outcome(False, {})
    cause = f"{card.name} returns from the graveyard"
    if s.dest.zone == "hand":
        if not game.zone_mgr.move_card(game, card, "graveyard", "hand",
                                       cause=cause):
            return Outcome(False, {})
        return Outcome(True, {ctx.controller: (handle_of(card),)})
    if not game.zone_mgr.move_card(game, card, "graveyard", "battlefield",
                                   cause=cause,
                                   controller_override=ctx.controller):
        return Outcome(False, {})
    if s.dest.tapped:                # CR 614.1c: it enters tapped
        card.tap()
    game.log.append(f"T{game.display_turn} P{ctx.controller+1}: {cause}"
                    f"{' tapped' if s.dest.tapped else ''}")
    game._handle_permanent_etb(card, ctx.controller)
    return Outcome(True, {ctx.controller: (handle_of(card),)})


_EXILED_PUTTERS = frozenset({SelectorKind.ALL_PLAYERS,
                             SelectorKind.OPPONENTS})


def exiled_to_battlefield(s: Any) -> bool:
    """"[then] put[s] all cards they exiled this way onto the battlefield"
    (CR 608.2c, 110.2): the cards an earlier exile of this resolution
    exiled, still in exile, put onto the battlefield by the player who put
    them there -- with a player-set actor, each player their own part of
    that result -- under that player's control."""
    d, r, actor = s.dest, s.ref, s.actor
    if not (s.verb is Verb.MOVE and isinstance(d, Destination)
            and dataclasses.replace(d, tapped=False)
            == Destination(zone="battlefield")
            and isinstance(r, Ref) and r.kind is RefKind.RESULT
            and isinstance(r.index, int) and r.part is RefPart.ALL
            and r.n is None and r.of is None):
        return False
    if isinstance(actor, Selector):
        actor_ok = (actor.kind in _EXILED_PUTTERS and actor.filter is None
                    and r.per_actor)
    else:
        actor_ok = actor is None and not r.per_actor
    return (actor_ok and not s.flags and s.target is None
            and s.target_slot is None and s.filter is None
            and s.amount is None and s.payload is None
            and s.duration is None and s.group is None
            and s.condition is None and not s.replaces
            and not s.alternatives and not s.optional and s.subject is None
            and s.other is None and s.chooser is Chooser.CONTROLLER)


def _exiled_parts(ctx: Resolution, s: EffectSpec,
                  actors: Tuple[int, ...]) -> list:
    """(putter, card) for each card of the named result still in exile as
    the same object it was exiled as (CR 400.7)."""
    produced = ctx.results.get(s.ref.index) or {}
    if s.ref.per_actor:
        parts = [(p, produced.get(p, ())) for p in actors]
    else:
        parts = [(ctx.controller,
                  tuple(h for v in produced.values() for h in v))]
    out = []
    for putter, handles in parts:
        for h in handles:
            if not isinstance(h, Handle) or h.zone != "exile":
                continue
            card = ctx.game.get_card_by_id(h.instance_id)
            if card is not None and card.zone == "exile" and any(
                    card is c for pl in ctx.game.players for c in pl.exile):
                out.append((putter, card))
    return out


def _put_exiled(ctx: Resolution, s: EffectSpec,
                actors: Tuple[int, ...]) -> Outcome:
    """Every card of the result enters the battlefield in one event (CR
    101.4) under the player who puts it, through the zone funnel; a card no
    permanent can be stays in exile (CR 400.4a). Their enter effects run
    once all of them have entered, so each sees the finished board (CR
    603.6a); they still run inside the resolution, not from the stack
    afterwards (CR 603.3; unit TRIG-DEFER)."""
    game = ctx.game
    cause = getattr(_source_object(ctx), "name", "")
    before = _exiled_before(ctx, s, actors)
    entering = _exiled_parts(ctx, s, actors)
    moved, entered = {}, []
    for putter, card in entering:
        if _NONPERMANENT_TYPES & set(card.template.card_types):
            continue
        if not game.zone_mgr.move_card(game, card, "exile", "battlefield",
                                       cause=cause,
                                       controller_override=putter):
            continue
        if s.dest.tapped:                    # CR 614.1c: it enters tapped
            card.tap()
        game.log.append(f"T{game.display_turn}: {cause} puts {card.name} "
                        f"onto the battlefield for P{putter + 1}")
        entered.append((card, putter))
        moved.setdefault(putter, []).append(handle_of(card))
    # The put is audited as it happens: what the cards' enter effects then
    # do (one exiling another) is a later event.
    _audit_exiled_put(ctx, before)
    for card, putter in entered:
        if card.zone == "battlefield":
            game._handle_permanent_etb(card, putter)
    return Outcome(bool(moved), {p: tuple(v) for p, v in moved.items()})


def _exiled_before(ctx: Resolution, s: EffectSpec,
                   actors: Tuple[int, ...]) -> list:
    """Observation only: (putter, card) for every card the named result
    holds that is in an exile zone now, read from the raw result and the
    raw zone lists (the putter: the player whose part it is when the
    reference is per player, else the controller); empty while the rules
    audit is off."""
    from . import rules_audit
    if not rules_audit.enabled():
        return []
    produced = ctx.results.get(s.ref.index) or {}
    in_exile = {id(c): c for pl in ctx.game.players for c in pl.exile}
    out = []
    for part, handles in produced.items():
        putter = part if s.ref.per_actor else ctx.controller
        if s.ref.per_actor and part not in actors:
            continue
        for h in handles:
            card = ctx.game.get_card_by_id(getattr(h, "instance_id", None))
            if card is not None and id(card) in in_exile:
                out.append((putter, card))
    return out


def _audit_exiled_put(ctx: Resolution, before) -> None:
    """CR 608.2c / 110.2, restated from the zones once every card has
    entered and before any enter effect runs: every permanent card of the
    result that was in exile as the put began is on the battlefield under
    the player who put it. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    for putter, card in before:
        if {t.value for t in card.template.card_types} & {"instant",
                                                          "sorcery"}:
            continue
        ok = card.zone == "battlefield" and card.controller == putter
        rules_audit.check(
            "608.2c/put_what_was_exiled", ok,
            f"{card.name}, exiled by this resolution, did not enter the "
            f"battlefield under P{putter + 1}", game=ctx.game)


def execute_move(ctx: Resolution, s: EffectSpec,
                 actors: Tuple[int, ...]) -> Outcome:
    if self_return_transformed(s):
        return _return_self_transformed(ctx, s)
    if getattr(ctx.ability, "from_zone", "") == "graveyard" \
            and self_return_from_graveyard(s):
        return _return_self_from_graveyard(ctx, s)
    named = _named_result(ctx, s)
    if getattr(named, "verb", None) is Verb.SEARCH \
            and (searched_to_battlefield(s) or searched_moved(s)):
        return _put_searched(ctx, s, actors)
    if getattr(named, "verb", None) is Verb.EXILE \
            and exiled_to_battlefield(s):
        return _put_exiled(ctx, s, actors)
    if land_from_hand(s):
        return _put_land_from_hand(ctx, s)
    if revealed_to_hand(s):
        return _put_revealed(ctx, s)
    return execute_move_to_hand(ctx, s, actors)


execute_move.supports = (lambda s: _move_to_hand_supported(s)
                         or self_return_transformed(s)
                         or searched_to_battlefield(s)
                         or searched_moved(s)
                         or exiled_to_battlefield(s)
                         or land_from_hand(s)
                         or revealed_to_hand(s))
# The self-return from the graveyard is the same printed spec as a
# battlefield self-bounce ("return ~ to your hand"); only the host's home
# zone (CR 113.6k) tells them apart, so it is admitted for a host homed there.
execute_move.supports_from = (lambda s, home: execute_move.supports(s) or (
    home == "graveyard" and self_return_from_graveyard(s)))
# A put of "it" / "them" binds an earlier instruction's result, and which
# instruction decides what is put: the cards a SEARCH found, or the card a
# REVEAL brought from outside the game. A result of any other instruction
# ("return that card to the battlefield instead", after a move) is neither.
def _move_result_verbs(s: Any) -> Any:
    verbs = set()
    if searched_to_battlefield(s) or searched_moved(s):
        verbs.add(Verb.SEARCH)
    if revealed_to_hand(s):
        verbs.add(Verb.REVEAL)
    if exiled_to_battlefield(s):
        verbs.add(Verb.EXILE)
    return frozenset(verbs) or None


execute_move.result_verbs = _move_result_verbs
# An unbound slot is the controller's choice through `choose_cards`, so a
# carrier with no targets to bind (the enter-trigger carrier) may take it.
execute_move.picks_unbound_slots = True


# ── EXILE the top N cards of your library; PERMIT to play them
#    (family card_flow, unit I: impulse draw) ────────────────────────────

# The exiled object groups this executor binds: the top of one player's
# library (the filter leaf's library-position row) -- the controller's own,
# or the trigger event's player's ("the top card of that player's library",
# R2). The executor evaluates these filter entries itself, by taking the
# top N of that library.
_LIBRARY_TOP = CardFilter(zone="library", owner="you", position="top")
_EVENT_PLAYER = Ref(RefKind.EVENT_PLAYER)
_DEFENDING_PLAYER = Ref(RefKind.DEFENDING_PLAYER)
_LIBRARY_OWNERS = ("you", _EVENT_PLAYER, _DEFENDING_PLAYER)


def _is_library_top(f: Any) -> bool:
    return isinstance(f, CardFilter) and f.owner in _LIBRARY_OWNERS \
        and f == dataclasses.replace(_LIBRARY_TOP, owner=f.owner, raw=f.raw)


def _library_owner(ctx: Resolution, f: CardFilter):
    """Whose library the position reads: the controller's ("your"), or
    the player the trigger event names ("that player's", or an attack's
    defending player; None with no event player, and nothing is
    exiled)."""
    if f.owner == "you":
        return ctx.controller
    return event_player(ctx, f.owner)


def _plain_exile(s: EffectSpec, mover: Any = None) -> bool:
    """An exile with nothing the executor does not perform: no choice, no
    branch, no destination or payload, the controller -- or `mover`, the
    one player the instruction names as the mover -- moves the cards."""
    return not (s.flags or s.optional or s.alternatives
                or s.group is not None or s.dest is not None
                or s.payload is not None or s.duration is not None
                or s.chooser is not Chooser.CONTROLLER
                or s.ref is not None or s.other is not None
                or s.target is not None or s.target_slot is not None
                or not (_acts_as_controller(s.actor)
                        or (mover is not None and s.actor == mover)))


def exile_top_supported(s: EffectSpec) -> bool:
    """"Exile the top <N> cards of your library" (or "of that player's
    library"), or "<that player | defending player> exiles the top <N>
    cards of their library": that library's top N cards move to exile
    through the zone funnel, face up (CR 406), into their owner's exile
    (CR 400.3); no draw (CR 121.1c)."""
    if s.verb is not Verb.EXILE or not _is_library_top(s.filter):
        return False
    owner = s.filter.owner
    if not _plain_exile(s, mover=owner if isinstance(owner, Ref) else None) \
            or s.subject is not None:
        return False
    return conditions.amount_supported(s.amount)


# "Exile all [the] cards from your hand" and "exile your hand": the whole of
# the controller's hand. The grammar types the quantifier two ways: as the
# spec's subject, a filter over every card it names ("all cards from your
# hand"), or as the zone taken whole ("your hand").
_YOUR_HAND = CardFilter(zone="hand", owner="you")
_YOUR_HAND_ENTRIES = (("zone", "hand"), ("owner", "you"))


def _is_your_hand(f: Any) -> bool:
    return isinstance(f, CardFilter) and \
        f == dataclasses.replace(_YOUR_HAND, raw=f.raw)


def _whole_hand(s: EffectSpec) -> bool:
    a, subj = s.amount, s.subject
    if subj is None:
        return (isinstance(a, Amount) and a.kind is AmountKind.WHOLE_ZONE
                and a == Amount(AmountKind.WHOLE_ZONE))
    return (a is None and isinstance(subj, Selector)
            and subj.kind is SelectorKind.FILTER and subj.player is None
            and subj.obj is None
            and sorted(subj.filter or ()) == sorted(_YOUR_HAND_ENTRIES))


def _exile_hand_supported(s: EffectSpec) -> bool:
    """"Exile all cards from your hand" / "exile your hand": every card in
    the controller's hand moves to exile through the zone funnel, face up
    (CR 406). Face down, a part of the hand, or another player's hand is
    refused."""
    return (s.verb is Verb.EXILE and _is_your_hand(s.filter)
            and _plain_exile(s) and _whole_hand(s))


# "Exile ~, then return ~ to the battlefield transformed [under its owner's
# / your control]" (CR 400.7, 712): the ability's own permanent leaves and
# a new object enters with its back face up. The two specs' shapes, read
# by the executors that run them and by the carriers that take them.
_RETURN_CONTROLLERS = ("owner", "you")


def _self_object(r: Any) -> bool:
    """"~": the ability's own object, whole and as it is now."""
    return (isinstance(r, Ref) and r.kind is RefKind.SELF and r.index is None
            and r.part is RefPart.ALL and r.n is None and r.of is None
            and not r.lki and not r.per_actor)


# The flags of a spec that are the sequencer's, not its executor's: "if
# you do" nests it in the then-branch of the instruction it follows (CR
# 608.2c), which the dispatcher runs only when that one was performed.
_SEQUENCED_FLAGS = frozenset({"if_you_do"})


def _names_only_its_ref(s: Any) -> bool:
    """The spec names its object only through `ref`: no target, filter,
    subject, amount, payload, duration, replacement or choice, and the
    controller ("you") acts. What the dispatcher sequences around the
    instruction -- a condition, "you may", "if you do" and the branches
    after it (CR 608.2c, 608.2d) -- is not the executor's to bind."""
    return (s.target is None and s.target_slot is None and s.filter is None
            and s.subject is None and s.other is None and s.amount is None
            and s.payload is None and s.duration is None
            and not s.replaces and s.flags <= _SEQUENCED_FLAGS
            and not s.alternatives and s.group is None and not s.residue
            and s.chooser is Chooser.CONTROLLER
            and _acts_as_controller(s.actor))


def self_exile(s: Any) -> bool:
    """"Exile ~": the ability's own permanent moves to exile."""
    return (s.verb is Verb.EXILE and _self_object(s.ref) and s.dest is None
            and _names_only_its_ref(s))


def self_return_transformed(s: Any) -> bool:
    """"Return ~ to the battlefield transformed under its owner's / your
    control": the card the ability's own exile moved enters with its back
    face up."""
    d = s.dest
    return (s.verb is Verb.MOVE and _self_object(s.ref)
            and _names_only_its_ref(s) and isinstance(d, Destination)
            and d.controller in _RETURN_CONTROLLERS
            and d == Destination(zone="battlefield", transformed=True,
                                 controller=d.controller))


def exile_found(s: EffectSpec) -> bool:
    """"[and] exile them": every card an earlier instruction of this
    resolution found (a search's result, CR 701.19a), from wherever it
    was found."""
    r = s.ref
    return (s.verb is Verb.EXILE and isinstance(r, Ref)
            and r.kind is RefKind.RESULT and isinstance(r.index, int)
            and r.part is RefPart.ALL and r.n is None and r.of is None
            and s.actor is None and s.target is None and s.target_slot is None
            and s.filter is None and s.amount is None and s.dest is None
            and s.payload is None and s.duration is None and s.group is None
            and not s.alternatives and not s.flags and not s.optional
            and s.subject is None and s.chooser is Chooser.CONTROLLER)


def graveyard_target_exile(s: Any) -> bool:
    """"[You may] exile [up to N] target <card> from <a | your | an
    opponent's> graveyard" (CR 701.13a): the cards chosen for the slot,
    still legal on resolution (CR 608.2b), move from their owner's
    graveyard to exile through the zone funnel (CR 400.7: each is a new
    object there). "You may" is the dispatcher's question (A35), asked
    before this runs."""
    if s.verb is not Verb.EXILE or s.flags or s.dest is not None:
        return False
    if s.alternatives or s.filter is not None or s.group is not None \
            or s.payload is not None or s.duration is not None \
            or s.amount is not None or s.chooser is not Chooser.CONTROLLER:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None \
            or not _acts_as_controller(s.actor):
        return False
    req = s.target
    return (s.target_slot is not None and req is not None
            and req.zone == "graveyard" and req.count_max >= 1
            and req.mode_group is None and not req.max_mana_value_is_x
            and bool(req.types) and set(req.types) <= _GRAVEYARD_CARD_TYPES)


def _exile_graveyard_targets(ctx: Resolution, s: EffectSpec) -> Outcome:
    """The slot's chosen cards that are still legal (`_bound_cards`), or,
    for a slot no target was chosen for (an enter trigger's, A36), the
    controller's pick (`_owner_picks`), each moved graveyard -> exile."""
    source = _source_object(ctx)
    slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
    cards = (_bound_cards(ctx, s, source, slot) if slot
             else _owner_picks(ctx, s, source))
    cause = getattr(source, "name", "")
    moved = []
    for card in cards:
        if ctx.game.zone_mgr.move_card(ctx.game, card, "graveyard", "exile",
                                       cause=cause):
            moved.append(handle_of(card))
    _audit_graveyard_targets_exiled(ctx, cards)
    return Outcome(bool(moved), {ctx.controller: tuple(moved)})


def _audit_graveyard_targets_exiled(ctx: Resolution, cards) -> None:
    """CR 701.13a, restated from the cards' zones: every card the exile
    bound in a graveyard is in exile afterwards. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    left = [c.name for c in cards if c.zone != "exile"]
    rules_audit.check("701.13/graveyard_target_exiled", not left,
                      f"chosen in a graveyard but not exiled: {left}",
                      game=ctx.game)


def exile_target_supported(s: EffectSpec) -> bool:
    """"Exile [up to N] target <permanent>": the permanents chosen for the
    slot, the controller choosing (CR 701.13a)."""
    req = s.target
    return (s.verb is Verb.EXILE and req is not None
            and s.target_slot is not None and req.zone == "battlefield"
            and req.mode_group is None and not req.max_mana_value_is_x
            and _plain_participants(s) and not s.flags and s.actor is None
            and s.ref is None and s.amount is None and s.subject is None
            and s.other is None)


def _exile_targets(ctx: Resolution, s: EffectSpec) -> Outcome:
    """Each chosen permanent still a legal target (CR 608.2b) moves from
    the battlefield to exile through the zone funnel (CR 701.13a)."""
    source = _source_object(ctx)
    cause = getattr(source, "name", "")
    slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
    out = {}
    for value in slot:
        perm = _bind_recipient(ctx, s.target, source, value)
        if perm is None or isinstance(perm, int):
            continue
        controller, h = perm.controller, handle_of(perm)
        if ctx.game.zone_mgr.move_card(ctx.game, perm, "battlefield", "exile",
                                       cause=cause):
            ctx.game.log.append(
                f"T{ctx.game.display_turn} P{ctx.controller+1}: "
                f"{cause} exiles {perm.name}")
            out.setdefault(controller, []).append(h)
        _audit_target_exiled(ctx, perm)
    return Outcome(bool(out), {p: tuple(v) for p, v in out.items()})


def _audit_target_exiled(ctx: Resolution, perm: Any) -> None:
    """CR 701.13a, restated from the zones: a permanent the exile owner
    was asked to exile -- the chosen target, still legal -- is no longer
    on the battlefield. Observation only."""
    from . import rules_audit
    if rules_audit.enabled():
        rules_audit.check(
            "701.13a/target_exiled",
            all(perm is not p for pl in ctx.game.players
                for p in pl.battlefield),
            f"{getattr(_source_object(ctx), 'name', '?')} left "
            f"{perm.name} on the battlefield", game=ctx.game)


def exile_until_leaves(s: EffectSpec) -> bool:
    """"[You may] exile [up to N] target <permanent> until ~ leaves the
    battlefield" (CR 610.3): the permanents chosen for the slot, the
    controller choosing, each exiled through the zone funnel's linked
    exile (`ZoneManager.exile_until_leaves`), which returns it to the
    battlefield under its owner's control when the source leaves (CR
    610.3c). "You may" is the dispatcher's question (A35), asked before
    this runs."""
    d, req = s.duration, s.target
    return (s.verb is Verb.EXILE and req is not None
            and s.target_slot is not None and req.zone == "battlefield"
            and req.mode_group is None and not req.max_mana_value_is_x
            and getattr(d, "kind", None) is DurationKind.UNTIL_LEAVES
            and d.obj is None and not s.alternatives and s.filter is None
            and s.group is None and s.dest is None and s.payload is None
            and s.chooser is Chooser.CONTROLLER and not s.flags
            and s.actor is None and s.ref is None and s.amount is None
            and s.subject is None and s.other is None)


def _exile_until_source_leaves(ctx: Resolution, s: EffectSpec) -> Outcome:
    """CR 610.3a: a source no longer on the battlefield as the object the
    ability came from exiles nothing. Else each chosen permanent still a
    legal target (CR 608.2b) is exiled until that object leaves (CR
    610.3)."""
    source = _source_on_battlefield(ctx)
    if source is None:
        return Outcome(False, {})
    slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
    out = {}
    for value in slot:
        perm = _bind_recipient(ctx, s.target, source, value)
        if perm is None or isinstance(perm, int):
            continue
        controller, h = perm.controller, handle_of(perm)
        if ctx.game.zone_mgr.exile_until_leaves(ctx.game, perm, source,
                                                cause=source.name):
            ctx.game.log.append(
                f"T{ctx.game.display_turn} P{ctx.controller+1}: "
                f"{source.name} exiles {perm.name} until it leaves the "
                f"battlefield")
            out.setdefault(controller, []).append(h)
        _audit_target_exiled(ctx, perm)
    return Outcome(bool(out), {p: tuple(v) for p, v in out.items()})


def graveyard_description(f: Any) -> bool:
    """A description of cards in a graveyard that its one owner reads as it
    reads a permanent's (`effect_conditions.description_supported`): "all
    creature cards", "all cards". The graveyard is anyone's or "your"; a
    characteristic bound is refused."""
    return (isinstance(f, CardFilter) and f.zone == "graveyard"
            and not f.zones and f.owner in ("any", "you")
            and f.controller == "any" and not f.stat_bounds
            and conditions.description_supported(
                dataclasses.replace(f, zone="battlefield", owner="any")))


_GRAVEYARD_EXILE_ACTORS = frozenset({SelectorKind.ALL_PLAYERS,
                                     SelectorKind.OPPONENTS})


def mass_graveyard_exile(s: EffectSpec) -> bool:
    """"Exile all <description> cards from all graveyards" / "from your
    graveyard", and "<each player | each opponent> exiles all
    <description> cards from their graveyard" (CR 406.2): every card the
    description admits in each graveyard the instruction names, with no
    choice (the grammar types "all <noun>" as a filter subject with no
    amount). A player-set actor names each of its players' own graveyard,
    as an edict's names each one's battlefield."""
    actor, subj, f = s.actor, s.subject, s.filter
    if not (s.verb is Verb.EXILE and s.amount is None
            and isinstance(subj, Selector)
            and subj.kind is SelectorKind.FILTER
            and graveyard_description(f)):
        return False
    actor_ok = actor is None or (
        isinstance(actor, Selector) and actor.kind in _GRAVEYARD_EXILE_ACTORS
        and actor.filter is None and f.owner == "any")
    return (actor_ok and s.target is None and s.target_slot is None
            and s.ref is None and s.other is None and s.dest is None
            and s.payload is None and s.duration is None and s.group is None
            and s.condition is None and not s.replaces
            and not s.alternatives and not s.flags and not s.optional)


def _graveyards_named(ctx: Resolution, s: EffectSpec,
                      actors: Tuple[int, ...]) -> Tuple[int, ...]:
    if s.actor is not None:
        return tuple(actors)
    if s.filter.owner == "you":
        return (ctx.controller,)
    return tuple(range(len(ctx.game.players)))


def _exile_graveyard_cards(ctx: Resolution, s: EffectSpec,
                           actors: Tuple[int, ...]) -> Outcome:
    """Each named graveyard's cards the description admits move to exile
    together, through the zone funnel; what each player exiled is that
    player's part of the result ("the cards they exiled this way")."""
    g = dataclasses.replace(s.filter, zone="battlefield", owner="any")
    cause = getattr(_source_object(ctx), "name", "")
    named = _graveyards_named(ctx, s, actors)
    chosen = {p: [c for c in ctx.game.players[p].graveyard
                  if conditions.permanent_described(c, g)] for p in named}
    out = {}
    for p in named:
        for card in chosen[p]:
            if ctx.game.zone_mgr.move_card(ctx.game, card, "graveyard",
                                           "exile", cause=cause):
                out.setdefault(p, []).append(handle_of(card))
    if out:
        ctx.game.log.append(
            f"T{ctx.game.display_turn}: {cause} exiles "
            + "; ".join(f"P{p + 1}: {len(v)} card(s)"
                        for p, v in sorted(out.items()))
            + " from graveyards")
    _audit_graveyard_exiled(ctx, s, actors)
    return Outcome(bool(out), {p: tuple(v) for p, v in out.items()})


def _audit_graveyard_exiled(ctx: Resolution, s: EffectSpec,
                            actors: Tuple[int, ...]) -> None:
    """CR 406.2, restated from the raw spec and the raw printed types of
    the cards left in each graveyard it names (the actors' own; else
    "your" or every graveyard): none of the card types the description
    lists remains (a description with no type list: no card remains).
    Observation only; a description with more than types is left to its
    owner."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    f = s.filter
    if set(dict(f.as_tuple())) - {"zone", "types", "owner"}:
        return
    if s.actor is not None:
        named = tuple(actors)
    elif dict(f.as_tuple()).get("owner") == "you":
        named = (ctx.controller,)
    else:
        named = tuple(range(len(ctx.game.players)))
    for p in named:
        left = [c.name for c in ctx.game.players[p].graveyard
                if not f.types
                or {t.value for t in c.template.card_types} & set(f.types)]
        rules_audit.check(
            "406.2/exile_all_described", not left,
            f"P{p + 1}'s graveyard still holds {left} after "
            f"{getattr(_source_object(ctx), 'name', '?')} exiled every "
            f"such card", game=ctx.game)


def _exile_supported(s: EffectSpec) -> bool:
    """The top N of a library, the controller's whole hand, the ability's
    own permanent ("exile ~"), the cards an earlier instruction found
    ("exile them"), the cards chosen in a graveyard, every described card
    in the graveyards named, or the permanents chosen on the battlefield,
    for good or until the source leaves. Any other exile is refused."""
    return (exile_top_supported(s) or _exile_hand_supported(s)
            or self_exile(s) or exile_found(s) or graveyard_target_exile(s)
            or mass_graveyard_exile(s)
            or exile_target_supported(s) or exile_until_leaves(s))


def _exile_them(ctx: Resolution, s: EffectSpec) -> Outcome:
    """Each found card still where it was found (the same object, CR
    400.7) moves to exile through the zone funnel."""
    produced = ctx.results.get(s.ref.index) or {}
    cause = getattr(_source_object(ctx), "name", "")
    found, moved = [], []
    for handles in produced.values():
        for h in handles:
            card = ctx.game.get_card_by_id(h.instance_id) \
                if isinstance(h, Handle) else None
            if card is None or card.zone != h.zone:
                continue
            found.append(card)
            if ctx.game.zone_mgr.move_card(ctx.game, card, card.zone,
                                           "exile", cause=cause):
                moved.append(handle_of(card))
    _audit_found_exiled(ctx, found)
    return Outcome(bool(moved), {ctx.controller: tuple(moved)})


def _audit_found_exiled(ctx: Resolution, found) -> None:
    """CR 701.19a / 608.2c, restated from the cards' zones: every card the
    search found, still where it was found, is in exile after "exile
    them". Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    left = [c.name for c in found if c.zone != "exile"]
    rules_audit.check("701.19/found_exiled", not left,
                      f"found but not exiled: {left}", game=ctx.game)


def _source_on_battlefield(ctx: Resolution) -> Any:
    """The ability's source, still on the battlefield as the object the
    ability came from -- not one that has since left and come back (CR
    400.7); None otherwise. What "~" names in an instruction that acts on
    the source permanent."""
    card, src = _source_object(ctx), ctx.source
    if card is None or card.zone != "battlefield" or src is None \
            or src.zone != "battlefield" \
            or card.battlefield_entry_seq != src.entry_seq:
        return None
    return card


def _exile_self(ctx: Resolution) -> Outcome:
    """"Exile ~" (CR 400.7): the source, still on the battlefield as the
    object the ability came from -- not one that has since left and come
    back -- moves to exile through the zone funnel."""
    card = _source_on_battlefield(ctx)
    if card is None:
        return Outcome(False, {})
    if not ctx.game.zone_mgr.move_card(ctx.game, card, "battlefield",
                                       "exile", cause=card.name):
        return Outcome(False, {})
    return Outcome(True, {ctx.controller: (handle_of(card),)})


def _audit_hand_exiled(ctx: Resolution, player: Any) -> None:
    """CR 406, restated from the zone itself: after "exile all cards from
    your hand" no card is left in that hand. Observation only."""
    from . import rules_audit
    if rules_audit.enabled():
        rules_audit.check(
            "406/exile_all_cards_from_hand", not player.hand,
            f"{len(player.hand)} card(s) left in hand after "
            f"{getattr(_source_object(ctx), 'name', '?')} exiled it",
            game=ctx.game)


def _exile_hand(ctx: Resolution) -> Outcome:
    player = ctx.game.players[ctx.controller]
    cause = getattr(_source_object(ctx), "name", "")
    moved = []
    for card in list(player.hand):
        if ctx.game.zone_mgr.move_card(ctx.game, card, "hand", "exile",
                                       cause=cause):
            moved.append(handle_of(card))
    _audit_hand_exiled(ctx, player)
    return Outcome(bool(moved), {ctx.controller: tuple(moved)})


def execute_exile(ctx: Resolution, s: EffectSpec,
                  actors: Tuple[int, ...]) -> Outcome:
    if self_exile(s):
        return _exile_self(ctx)
    if exile_found(s):
        return _exile_them(ctx, s)
    if graveyard_target_exile(s):
        return _exile_graveyard_targets(ctx, s)
    if mass_graveyard_exile(s):
        return _exile_graveyard_cards(ctx, s, actors)
    if exile_target_supported(s):
        return _exile_targets(ctx, s)
    if exile_until_leaves(s):
        return _exile_until_source_leaves(ctx, s)
    if _is_your_hand(s.filter):
        return _exile_hand(ctx)
    n = _amount(ctx, s)
    owner = _library_owner(ctx, s.filter)
    if owner is None:
        return Outcome(False, {})
    cards = list(ctx.game.players[owner].library[:max(0, n)])
    cause = getattr(_source_object(ctx), "name", "")
    moved = []
    for card in cards:
        if ctx.game.zone_mgr.move_card(ctx.game, card, "library", "exile",
                                       cause=cause):
            moved.append(handle_of(card))
    return Outcome(bool(moved), {ctx.controller: tuple(moved)})


execute_exile.supports = _exile_supported
# A graveyard target's exile runs in the card-flow family, and beside a
# token or counter instruction in that family (unit GX), and in a step,
# attack, cast or enter trigger (units BT, AK, CT.2, XL); a battlefield
# target's, in a cast trigger (unit UG), and until the source leaves, in an
# enter trigger (unit XL); every other exile shape is unrestricted, as
# before.
execute_exile.allowed_families = (
    lambda s: frozenset({FAMILY_CARD_FLOW, FAMILY_TOKENS_COUNTERS,
                         FAMILY_STEP_TRIGGER, FAMILY_ATTACK_TRIGGER,
                         FAMILY_CAST_TRIGGER, FAMILY_ENTER_EXILE})
    if graveyard_target_exile(s)
    else frozenset({FAMILY_CAST_TRIGGER}) if exile_target_supported(s)
    else frozenset({FAMILY_ENTER_EXILE}) if exile_until_leaves(s)
    else None)
# An enter trigger's graveyard target nobody chose is its controller's pick
# through `choose_cards` (A36), as for the graveyard MOVE.
execute_exile.picks_unbound_slots = True

# The durations a permission to play is bound with: "this turn" and "until
# the end of your next turn" (bound to the controller and the turn now).
_PERMIT_DURATIONS = frozenset({DurationKind.THIS_TURN,
                               DurationKind.UNTIL_END_OF_YOUR_NEXT_TURN})


def outside_permit(s: EffectSpec) -> bool:
    """"You may play a card you own from outside the game this turn" (CR
    400.11a, 601.2a): one play, this turn, of a card its controller owns
    outside the game that the description admits -- any of them, chosen as
    it is played."""
    m, a = s.payload, s.amount
    return (s.verb is Verb.CONTINUOUS and isinstance(m, Modification)
            and m.kind is ModKind.PERMIT and m.action in ("play", "cast")
            and not m.data and outside_description(s.filter)
            and isinstance(a, Amount) and a.kind is AmountKind.LITERAL
            and a.n == 1 and s.duration is not None
            and s.duration.kind is DurationKind.THIS_TURN
            and s.ref is None and not s.flags and not s.optional
            and not s.alternatives and s.group is None and s.dest is None
            and s.chooser is Chooser.CONTROLLER and s.subject is None
            and s.other is None and s.target is None
            and s.target_slot is None and _acts_as_controller(s.actor))


def _permit_supported(s: EffectSpec) -> bool:
    """"You may play / cast those cards <duration>" (CR 305.1, 601.2a): the
    controller may play (or cast) the objects an earlier spec of the host
    produced, while the bound duration lasts, through the one rule-effect
    owner (`continuous_effects.register_effect`, read by
    `rules_query.play_permitted`). Or one card it owns outside the game
    (`outside_permit`)."""
    if outside_permit(s):
        return True
    m = s.payload
    if s.verb is not Verb.CONTINUOUS or not isinstance(m, Modification) \
            or m.kind is not ModKind.PERMIT or m.action not in ("play", "cast") \
            or m.data:
        return False
    ref = s.ref
    if not (isinstance(ref, Ref) and ref.kind is RefKind.RESULT
            and isinstance(ref.index, int) and ref.of is None
            and ref.n is None and ref.part is RefPart.ALL):
        return False
    if s.duration is None or s.duration.kind not in _PERMIT_DURATIONS:
        return False
    if s.flags or s.optional or s.alternatives or s.filter is not None \
            or s.group is not None or s.dest is not None \
            or s.amount is not None or s.chooser is not Chooser.CONTROLLER:
        return False
    return (s.subject is None and s.other is None and s.target is None
            and s.target_slot is None and _acts_as_controller(s.actor))


def execute_permit(ctx: Resolution, s: EffectSpec,
                   actors: Tuple[int, ...]) -> Outcome:
    from .effect_model import THIS_TURN as _THIS_TURN
    from .effect_model import permit_play, until_end_of_your_next_turn
    if outside_permit(s):
        # Every card the description admits is playable, and one play
        # spends the permission (`ContinuousEffectsManager.spend_play`).
        cards = [c.instance_id for c in outside_the_game_cards(
            ctx.game, ctx.controller, s.filter)]
        if not cards:
            return Outcome(False, {})
        ctx.game.continuous_effects.register_effect(permit_play(
            ctx.controller, cards, s.payload.action, _THIS_TURN,
            source_id=ctx.source.instance_id, zone="sideboard",
            plays=s.amount.n))
        return Outcome(True, {ctx.controller: tuple(cards)})
    produced = [v for per in (ctx.results.get(s.ref.index) or {}).values()
                for v in per]
    objects = []
    for h in produced:
        if not isinstance(h, Handle) or h.zone != "exile":
            continue
        # CR 608.2b: an exiled card that has since left exile is not "those
        # cards" any more.
        card = ctx.game.get_card_by_id(h.instance_id)
        if card is not None and card.zone == "exile":
            objects.append(card.instance_id)
    if not objects:
        return Outcome(False, {})
    duration = (_THIS_TURN if s.duration.kind is DurationKind.THIS_TURN
                else until_end_of_your_next_turn(ctx.controller,
                                                 ctx.game.turn_number))
    ctx.game.continuous_effects.register_effect(permit_play(
        ctx.controller, objects, s.payload.action, duration,
        source_id=ctx.source.instance_id))
    return Outcome(True, {ctx.controller: tuple(objects)})


execute_permit.supports = _permit_supported


# ── DRAW (family card_flow, R2) ───────────────────────────────────────

def _draw_supported(s: EffectSpec) -> bool:
    """"Draw <N> cards" by the controller: through the one draw owner,
    `GameState.draw_cards` (CR 121.1), which counts the draw and fans out
    its triggers. Any other drawer ("target player", "that player", "each
    player"), an optional draw, or any other shape is refused."""
    if s.verb is not Verb.DRAW:
        return False
    # "If you do, draw ..." sits in its named action's branch, which the
    # dispatcher runs only when that action was performed (CR 608.2c).
    if s.flags - {"if_you_do"} or s.optional or s.alternatives \
            or s.filter is not None \
            or s.group is not None or s.dest is not None \
            or s.payload is not None or s.duration is not None \
            or s.chooser is not Chooser.CONTROLLER:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None \
            or s.target is not None or s.target_slot is not None \
            or not _acts_as_controller(s.actor):
        return False
    return conditions.amount_supported(s.amount) or result_count(s.amount)


def execute_draw(ctx: Resolution, s: EffectSpec,
                 actors: Tuple[int, ...]) -> Outcome:
    n = _amount(ctx, s)
    if n <= 0:
        return Outcome(False, {})
    drawn = ctx.game.draw_cards(ctx.controller, n)
    if drawn:
        ctx.game.log.append(
            f"T{ctx.game.display_turn} P{ctx.controller + 1}: "
            f"{getattr(_source_object(ctx), 'name', '?')} → draw "
            f"{len(drawn)} ({', '.join(c.name for c in drawn)})")
    return Outcome(bool(drawn),
                   {ctx.controller: tuple(handle_of(c) for c in drawn)})


execute_draw.supports = _draw_supported


# ── DISCARD (family cast_trigger, unit CT) ────────────────────────────

def discard_supported(s: EffectSpec) -> bool:
    """"[You may] discard <N> card(s)" by the controller, or "<target
    player | each opponent> discards <N> card(s)" by the players named,
    each of their own choice (CR 701.9a-b): each card through the one
    discard funnel (`GameState.discard_card`, where madness and the discard
    count live), chosen by the discarder's discard choice
    (`callbacks.choose_discard`). "You may" is the dispatcher's question
    (A35), asked before this runs. A random or filtered discard, a discard
    another player chooses, or any other shape is refused."""
    if s.verb is not Verb.DISCARD or s.flags or s.alternatives:
        return False
    f = s.filter
    if not (isinstance(f, CardFilter) and f.zone == "hand"
            and f == CardFilter(zone="hand", raw=f.raw)):
        return False
    a = s.amount
    if not (a is None or (a.kind is AmountKind.LITERAL and a.n >= 1)):
        return False
    shaped = (s.target is None and s.target_slot is None and s.ref is None
              and s.subject is None and s.other is None and s.dest is None
              and s.payload is None and s.duration is None
              and s.group is None)
    if s.chooser is Chooser.CONTROLLER:
        return shaped and _acts_as_controller(s.actor)
    return (shaped and s.chooser is Chooser.PARTICIPANT
            and _discarders_named(s.actor))


def _discarders_named(actor: Any) -> bool:
    """A player set relative to the controller, or a chosen player: each
    discards cards of their own choice (CR 701.9b)."""
    return ((isinstance(actor, Selector) and actor.kind in _EDICT_ACTORS
             and actor.filter is None)
            or (isinstance(actor, Ref) and actor.kind is RefKind.TARGET))


def execute_discard(ctx: Resolution, s: EffectSpec,
                    actors: Tuple[int, ...]) -> Outcome:
    """Each discarder -- the controller, or the players the instruction
    names, in APNAP order -- discards N cards of their choice, one at a
    time, through the discard funnel."""
    game = ctx.game
    n = s.amount.n if s.amount is not None else 1
    source = _source_object(ctx)
    cause = getattr(source, "name", "") or "discard"
    per_player = []
    for player in actors:
        discarded = []
        for _ in range(n):
            hand = list(game.players[player].hand)
            if not hand:
                break
            own = _discarder_chooses(ctx, s, player)
            _audit_discard_chooser(game, s, own)
            card = game.callbacks.choose_discard(
                game, player, hand, self_discard=own)
            if card is None or all(card is not c for c in hand):
                card = hand[0]
            game.discard_card(player, card, cause=cause)
            _audit_discarded(game, player, card)
            discarded.append(handle_of(card))
        per_player.append((player, tuple(discarded)))
    return Outcome(any(d for _p, d in per_player), dict(per_player))


def _discarder_chooses(ctx: Resolution, s: EffectSpec, player: int) -> bool:
    """CR 701.9b: the discarding player chooses the card -- every shape
    this executor runs is "<players> discard(s)", the discarder's own
    choice (`discard_supported`), whoever controls the ability."""
    return True


def _audit_discard_chooser(game: Any, s: EffectSpec, own: bool) -> None:
    """Rules audit (CR 701.9b), restated from the instruction's chooser: a
    discard its discarder chooses (CONTROLLER acting as the controller, or
    PARTICIPANT, each named player for themselves) is offered to the
    discarder as its own choice. Observation only."""
    from .rules_audit import enabled as _audit_on, check as _audit_check
    if not _audit_on():
        return
    discarder_picks = s.chooser in (Chooser.CONTROLLER, Chooser.PARTICIPANT)
    _audit_check("701.9b/discarder_chooses", own == discarder_picks,
                 f"discard chooser {s.chooser.value}: offered as "
                 f"{'own' if own else 'another player'}'s choice",
                 game=game)


def _audit_discarded(game: Any, player: int, card: Any) -> None:
    """Rules audit (CR 701.9a), restated from the raw zones: a card
    discarded leaves its discarder's hand for their graveyard (or exile,
    where a madness card goes, CR 702.35a). Observation only."""
    from .rules_audit import enabled as _audit_on, check as _audit_check
    if not _audit_on():
        return
    hand = game.players[player].hand
    _audit_check("701.9a/discarded",
                 all(card is not c for c in hand)
                 and card.zone in ("graveyard", "exile"),
                 f"{card.name} was discarded but is in {card.zone}",
                 game=game)


execute_discard.supports = discard_supported
# Run where the cast-trigger and the attack carriers run it (units CT, AK).
execute_discard.allowed_families = lambda s: frozenset({FAMILY_CAST_TRIGGER,
                                                        FAMILY_ATTACK_TRIGGER})


# ── CREATE_TOKEN (family tokens_counters, R2; printed tokens, unit TK) ─

# The predefined tokens (CR 111.10) the token owner builds from their rules
# (`permanent_effects.PREDEFINED_TOKEN_KINDS`). Any other is refused.
_PREDEFINED_TOKENS = PREDEFINED_TOKEN_KINDS
# The printed player sets an instruction names as its acting players (CR
# 111.2 for tokens, CR 701.17a for a mill): each opponent, each player, or
# "you".
_PLAYER_SETS = frozenset({SelectorKind.OPPONENTS, SelectorKind.ALL_PLAYERS,
                          SelectorKind.PLAYER})


def _named_players_supported(actor: Any) -> bool:
    """The controller, a printed player set, the player chosen for a
    target slot ("target player creates ...", "target player mills ..."),
    or the player the trigger event names ("defending player mills ten
    cards", CR 506.2)."""
    return (_acts_as_controller(actor)
            or (isinstance(actor, Selector) and actor.kind in _PLAYER_SETS
                and actor.filter is None)
            or (isinstance(actor, Ref) and actor.kind is RefKind.TARGET)
            or is_event_player(actor))


def _create_token_supported(s: EffectSpec) -> bool:
    """"<Players> create(s) <N> <token>": each player the spec names
    creates them through the one token owner, `GameState.create_token` (CR
    111.2: they own and control them). The token is a predefined one the
    owner defines (CR 111.10), or one whose printed characteristics the
    owner builds from the typed spec (`permanent_effects.printed_token`,
    CR 111.3). A copy, or a token the owner does not build, is refused."""
    from .permanent_effects import printed_token
    p = s.payload
    if s.verb is not Verb.CREATE_TOKEN or not isinstance(p, TokenSpec):
        return False
    # A token put onto the battlefield attacking was never declared as an
    # attacker (CR 508.4): not modelled, so refused.
    if p.attacking:
        return False
    if p.predefined is not None:
        if p.predefined not in _PREDEFINED_TOKENS or dataclasses.replace(
                p, tapped=False) != TokenSpec(predefined=p.predefined):
            return False
    elif printed_token(p) is None:
        return False
    if s.flags or s.optional or s.alternatives or s.filter is not None \
            or s.group is not None or s.dest is not None \
            or s.duration is not None or s.chooser is not Chooser.CONTROLLER:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None \
            or s.target is not None or s.target_slot is not None \
            or not _named_players_supported(s.actor):
        return False
    return conditions.amount_supported(s.amount)


def execute_create_token(ctx: Resolution, s: EffectSpec,
                         actors: Tuple[int, ...]) -> Outcome:
    n = _amount(ctx, s)
    if n <= 0:
        return Outcome(False, {})
    p = s.payload
    created = []
    for player in actors:
        if p.predefined is not None:
            tokens = ctx.game.create_token(player, p.predefined, count=n,
                                           tapped=p.tapped)
        else:
            tokens = ctx.game.create_token(player, "", count=n, token_spec=p)
        created.append((player, tuple(tokens)))
    made = {player: tokens for player, tokens in created if tokens}
    _audit_tokens(ctx, s, made)
    return Outcome(bool(made), {player: tuple(handle_of(t) for t in tokens)
                                for player, tokens in made.items()})


def _audit_tokens(ctx: Resolution, s: EffectSpec, made: dict) -> None:
    """CR 111.2 / 111.3, restated from the spec's raw fields (not from the
    owner's builder): a token is owned and controlled by the player who
    created it, and a printed one has the power, toughness, card types,
    subtypes and colours its creator printed (a predefined one's are its
    CR 111.10 rule's, audited by the token owner). Observation only."""
    from . import rules_audit
    p = s.payload
    if not rules_audit.enabled():
        return
    problems = []
    for player, tokens in made.items():
        for t in tokens:
            tt = t.template
            if t.controller != player or t.owner != player:
                problems.append(f"{t.name} controlled by P{t.controller + 1}, "
                                f"created by P{player + 1}")
            if p.predefined is not None:
                continue
            if p.power is not None and (tt.power, tt.toughness) != \
                    (p.power.n, p.toughness.n):
                problems.append(f"{t.name} is {tt.power}/{tt.toughness}")
            if {c.value for c in tt.card_types} != set(p.types):
                problems.append(f"{t.name} has types {tt.card_types}")
            if [x.lower() for x in tt.subtypes] != list(p.subtypes):
                problems.append(f"{t.name} has subtypes {tt.subtypes}")
            if {c.value for c in tt.colors} != set(p.colors):
                problems.append(f"{t.name} has colours {tt.colors}")
    source = _source_object(ctx)
    rules_audit.check("111.3/token_characteristics", not problems,
                      f"{getattr(source, 'name', '?')}: {'; '.join(problems)}",
                      game=ctx.game)
    # The restatements from the instruction's printed text belong to the
    # token owner (an executor reads no text, `audit_token_instruction`).
    audit_token_instruction(ctx.game, s.raw, made,
                            getattr(source, 'name', '?'))


execute_create_token.supports = _create_token_supported


# ── PUT_COUNTERS: +1/+1 counters on each permanent a description admits
# (family tokens_counters, units PO and PF) ──────────────────────────────

_PLUS_ONE = ("+1/+1",)
_CREATURE_ENTRY = ("types", ("creature",))


def _counter_recipient_players(ctx: Resolution, controller_ref: Any) -> set:
    """The player whose permanents a team counter covers: the controller
    ("you control") or the player chosen for a target slot ("target
    player controls")."""
    if controller_ref == "you":
        return {ctx.controller}
    if isinstance(controller_ref, Ref) and controller_ref.kind is RefKind.TARGET \
            and isinstance(controller_ref.index, int) \
            and controller_ref.index < len(ctx.chosen):
        return {v for v in ctx.chosen[controller_ref.index]
                if isinstance(v, int) and not isinstance(v, bool)}
    return set()


def team_counters_supported(s: EffectSpec) -> bool:
    """"Put N +1/+1 counter(s) on each <description> <you control | target
    player controls>" (CR 122.1, 608.2h): every permanent that player
    controls that the description admits as the instruction resolves
    (`effect_conditions.permanent_described`, unit PF) gets N. N is one
    per counter noun ("two +1/+1 counters" is typed as two) times a printed
    amount. A description the owner cannot read is refused whole."""
    from .effect_spec import CounterSpec
    p, subj, a, f = s.payload, s.subject, s.amount, s.filter
    if not (s.verb is Verb.PUT_COUNTERS and isinstance(p, CounterSpec)
            and p.kinds and set(p.kinds) == set(_PLUS_ONE) and not p.choice
            and (a is None or (isinstance(a, Amount)
                               and a.kind is AmountKind.LITERAL
                               and a.n > 0))
            and isinstance(subj, Selector) and subj.kind is SelectorKind.FILTER
            and isinstance(f, CardFilter)
            and dict(subj.filter or ()) == dict(f.as_tuple())
            and conditions.description_supported(f)):
        return False
    who = f.controller
    return ((who == "you" or (isinstance(who, Ref)
                              and who.kind is RefKind.TARGET
                              and isinstance(who.index, int)))
            and s.target is None and s.target_slot is None and s.ref is None
            and s.actor is None and s.dest is None and s.duration is None
            and s.group is None and not s.alternatives and not s.flags
            and not s.optional and s.chooser is Chooser.CONTROLLER)


def _keyword_counter(kind: str) -> bool:
    """A keyword counter (CR 122.1b: "flying", "first strike", ...), which
    the engine does not model: the engine's keyword vocabulary."""
    from .cards import Keyword
    return kind.replace(" ", "_") in {k.value for k in Keyword}


def one_object_counters_supported(s: EffectSpec) -> bool:
    """"Put <a | N> <kind> counter(s) on <~ | target permanent>" (CR 122.1):
    printed kinds, a printed count, on the ability's own source while it is
    the object the ability came from (CR 400.7) or on the one battlefield
    permanent its target slot names. Keyword counters (CR 122.1b) and a
    choice of kinds are refused."""
    p, a = s.payload, s.amount
    if s.verb is not Verb.PUT_COUNTERS or not isinstance(p, CounterSpec) \
            or not p.kinds or p.choice or s.flags \
            or any(k in ("those", "*", "") or _keyword_counter(k)
                   for k in p.kinds):
        return False
    if a is not None and _literal_n(a) is None:
        return False
    if s.optional or s.alternatives or s.filter is not None \
            or s.subject is not None or s.group is not None \
            or s.dest is not None or s.duration is not None \
            or s.actor is not None or s.chooser is not Chooser.CONTROLLER:
        return False
    req = s.target
    on_target = (s.target_slot is not None and req is not None
                 and req.zone == "battlefield" and req.count_max == 1
                 and req.mode_group is None and s.ref is None)
    return on_target or changes_own_source(s)


def _put_one_object(ctx: Resolution, s: EffectSpec) -> Outcome:
    """The counters on the one object, through the counter owner
    (`add_plus_counters` for +1/+1, the counter replacements applying;
    `adjust_counters` for every other kind)."""
    if s.target_slot is not None:
        slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
        perms = [ctx.game.get_card_by_id(getattr(v, "instance_id", v))
                 for v in slot]
        perms = [c for c in perms if c is not None and c.zone == "battlefield"]
    else:
        h = ctx.source
        src = ctx.game.get_card_by_id(h.instance_id) if h is not None else None
        perms = [src] if (src is not None and src.zone == "battlefield"
                          and h.zone == "battlefield"
                          and src.battlefield_entry_seq == h.entry_seq) else []
    times = _literal_n(s.amount) if s.amount is not None else 1
    source = _source_object(ctx)
    for perm in perms:
        for kind in s.payload.kinds:
            if kind in _PLUS_ONE:
                perm.add_plus_counters(times, ctx.game, source)
            else:
                perm.adjust_counters(kind, times)
            ctx.game.log.append(
                f"T{ctx.game.display_turn} P{ctx.controller + 1}: "
                f"{getattr(source, 'name', '')} puts {times} {kind} counter"
                f"{'s' if times > 1 else ''} on {perm.name}")
    return Outcome(bool(perms), {ctx.controller: tuple(handle_of(c) for c in perms)})


def execute_put_counters(ctx: Resolution, s: EffectSpec,
                         actors: Tuple[int, ...]) -> Outcome:
    """Each permanent the named player controls that the description admits
    now (the source too, unless "other") gets the counters, through the
    counter owner (`CardInstance.add_plus_counters`: the counter
    replacements apply) -- or, for one object, `_put_one_object`."""
    if not team_counters_supported(s):
        return _put_one_object(ctx, s)
    f = s.filter
    n = len(s.payload.kinds) * (s.amount.n if s.amount is not None else 1)
    source = _source_object(ctx)
    players = sorted(_counter_recipient_players(ctx, f.controller))
    seen = [(c, c.plus_counters) for p in players
            for c in ctx.game.players[p].battlefield]
    covered = [c for p in players
               for c in list(ctx.game.players[p].battlefield)
               if conditions.permanent_described(c, f, source=source)]
    before = [(c, c.plus_counters) for c in covered]
    for c in covered:
        c.add_plus_counters(n, ctx.game, source)
        ctx.game.log.append(
            f"T{ctx.game.display_turn} P{ctx.controller + 1}: "
            f"{getattr(source, 'name', '')} puts {n} +1/+1 counter"
            f"{'s' if n > 1 else ''} on {c.name}")
    _audit_counters_placed(ctx, before)
    _audit_described_counters(ctx, f, source, seen)
    return Outcome(bool(covered),
                   {ctx.controller: tuple(handle_of(c) for c in covered)})


# The description fields the auditor restates from printed characteristics;
# a description with any other field set is not restated.
_RESTATED_FIELDS = frozenset({"types", "all_types", "not_types", "subtypes",
                              "not_subtypes", "controller", "other",
                              "token"})


def _audit_described_counters(ctx: Resolution, f: CardFilter, source: Any,
                              seen: list) -> None:
    """CR 122.1, 608.2h, restated from the printed card types and subtypes
    of each permanent the named player controlled: every one the
    description admits got its counters. A permanent showing another face
    or whose types an effect changed is not restated. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    if {k for k, _v in f.as_tuple()} - _RESTATED_FIELDS:
        return
    missed = []
    for perm, was in seen:
        if perm.zone != "battlefield" or perm.is_transformed \
                or perm.cem_types_added or perm.cem_subtypes_added \
                or perm.cem_types_set is not None or perm.cem_types_removed:
            continue
        types = {t.value for t in perm.template.card_types}
        subtypes = {str(st).lower() for st in perm.template.subtypes or ()}
        described = ((not f.types or bool(types & f.types))
                     and f.all_types <= types and not types & f.not_types
                     and f.subtypes <= subtypes
                     and not subtypes & f.not_subtypes
                     and not (f.other and perm is source)
                     and (f.token is None
                          or bool(getattr(perm, "is_token", False)) == f.token))
        if described and perm.plus_counters <= was:
            missed.append(perm.name)
    rules_audit.check("122.1/described_counters", not missed,
                      f"{getattr(source, 'name', '?')} put no counter on "
                      f"{missed}", game=ctx.game)


execute_put_counters.supports = (
    lambda s: team_counters_supported(s) or one_object_counters_supported(s))
# The one-object shape is the zone-change carrier's (unit GY); every other
# family keeps the team shape only until each is measured with it.
execute_put_counters.allowed_families = (
    lambda s: None if team_counters_supported(s)
    else frozenset({FAMILY_ZONE_CHANGE_TRIGGER}))


# ── REMOVE_COUNTERS (CR 122.8) ─────────────────────────────────────────

# "Remove all counters from it": every kind (`CounterSpec.kinds` '*').
_EVERY_KIND = "*"


def remove_counters_supported(s: EffectSpec) -> bool:
    """"Remove <a | N | all> <kind> counter(s) from <~ | target permanent>":
    one fixed kind, or every kind with "all"; from the ability's own
    source while it is the object the ability came from (CR 400.7), or from
    the one battlefield permanent its target slot names. "Those counters"
    (a back-reference) and a choice of kinds are refused."""
    p = s.payload
    if s.verb is not Verb.REMOVE_COUNTERS or not isinstance(p, CounterSpec) \
            or p.choice or len(p.kinds) != 1 or s.flags:
        return False
    kind = p.kinds[0]
    if kind in ("those", ""):
        return False
    a = s.amount
    every = a is not None and a.kind is AmountKind.ALL
    if kind == _EVERY_KIND and not every:
        return False
    if a is not None and not every and _literal_n(a) is None:
        return False
    if s.optional or s.alternatives or s.filter is not None \
            or s.group is not None or s.dest is not None \
            or s.duration is not None or s.chooser is not Chooser.CONTROLLER:
        return False
    req = s.target
    on_target = (s.target_slot is not None and req is not None
                 and req.zone == "battlefield" and req.count_max == 1
                 and req.mode_group is None and s.ref is None)
    return on_target or changes_own_source(s)


def execute_remove_counters(ctx: Resolution, s: EffectSpec,
                            actors: Tuple[int, ...]) -> Outcome:
    """Remove the counters through the counter owner
    (`CardInstance.adjust_counters`; CR 122.3: removing more than there
    are removes what is there)."""
    if s.target_slot is not None:
        slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
        perms = [ctx.game.get_card_by_id(getattr(v, "instance_id", v))
                 for v in slot]
        perms = [c for c in perms if c is not None and c.zone == "battlefield"]
    else:
        # CR 400.7: the source while it is the object the ability came from.
        h = ctx.source
        src = ctx.game.get_card_by_id(h.instance_id) if h is not None else None
        perms = [src] if (src is not None and src.zone == "battlefield"
                          and h.zone == "battlefield"
                          and src.battlefield_entry_seq == h.entry_seq) else []
    kind = s.payload.kinds[0]
    every = s.amount is not None and s.amount.kind is AmountKind.ALL
    removed = False
    for perm in perms:
        kinds = ([k for k, n in perm.last_known().counters if n]
                 if kind == _EVERY_KIND else [kind])
        for k in kinds:
            have = perm.counter_count(k)
            n = have if every else (
                _literal_n(s.amount) if s.amount is not None else 1)
            n = min(n, have)
            if n <= 0:
                continue
            perm.adjust_counters(k, -n)
            removed = True
            ctx.game.log.append(
                f"T{ctx.game.display_turn} P{ctx.controller + 1}: "
                f"{n} {k} counter{'s' if n > 1 else ''} removed from {perm.name}")
    return Outcome(removed, {})


execute_remove_counters.supports = remove_counters_supported


def _audit_counters_placed(ctx: Resolution, before) -> None:
    """CR 122.1, restated from the counts: every creature the instruction
    covered has more +1/+1 counters than before it resolved. Observation
    only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    short = [c.name for c, was in before
             if c.zone == "battlefield" and c.plus_counters <= was]
    rules_audit.check("122.1/counters_placed", not short,
                      f"no counter put on {short}", game=ctx.game)


# ── KEYWORD_ACTION: amass (family tokens_counters, unit D) ────────────

def _amass_supported(s: EffectSpec) -> bool:
    """"Amass <subtype> N" (CR 701.47a), performed by its controller
    through the one owner, `GameState.amass`. Any other keyword action is
    refused."""
    p = s.payload
    if s.verb is not Verb.KEYWORD_ACTION or not isinstance(p, KeywordAction) \
            or p.name != "amass" or not p.subtype or p.expansion:
        return False
    if s.flags or s.optional or s.alternatives or s.filter is not None \
            or s.group is not None or s.dest is not None \
            or s.duration is not None or s.amount is not None \
            or s.chooser is not Chooser.CONTROLLER:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None \
            or s.actor is not None or s.target is not None \
            or s.target_slot is not None:
        return False
    return conditions.amount_supported(p.amount)


def execute_keyword_action(ctx: Resolution, s: EffectSpec,
                           actors: Tuple[int, ...]) -> Outcome:
    if manifest_dread(s):
        return _manifest_dread(ctx, s)
    # CR 701.47a: amassing 0 still creates the Army its player does not
    # control -- a 0/0, which state-based actions put into the graveyard.
    n = max(0, conditions.amount_value(ctx.game, ctx.controller,
                                       s.payload.amount, ctx.x_value))
    army = ctx.game.amass(ctx.controller, n, s.payload.subtype)
    _audit_amassed(ctx.game, ctx.controller)
    return Outcome(True, {ctx.controller: (handle_of(army),)})


def _audit_amassed(game: Any, controller: int) -> None:
    """Rules audit (CR 701.47a), restated from the battlefield: once an
    amass resolves, its player controls an Army creature -- the one they
    had, or the token it created. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    ok = any(c.effective_is_creature and "Army" in (c.effective_subtypes
                                                    or ())
             for c in game.players[controller].battlefield)
    rules_audit.check("701.47a/amass", ok,
                      f"P{controller + 1} amassed and controls no Army "
                      f"creature", game=game)


# ── KEYWORD_ACTION: manifest dread (unit MF) ─────────────────────────

def manifest_dread(s: Any) -> bool:
    """"Manifest dread" (CR 701.62a), by the ability's controller: the
    keyword action alone, as the grammar types it (its expansion is the CR
    definition, which `_manifest_dread` performs)."""
    p = s.payload
    if s.verb is not Verb.KEYWORD_ACTION or not isinstance(p, KeywordAction) \
            or p.name != "manifest dread" or p.amount is not None \
            or p.subtype:
        return False
    if s.flags or s.optional or s.alternatives or s.filter is not None \
            or s.group is not None or s.dest is not None \
            or s.duration is not None or s.amount is not None \
            or s.chooser is not Chooser.CONTROLLER:
        return False
    return (s.subject is None and s.ref is None and s.other is None
            and s.target is None and s.target_slot is None
            and (s.actor is None or _acts_as_controller(s.actor)))


def _manifest_dread(ctx: Resolution, s: EffectSpec) -> Outcome:
    """CR 701.62a: the controller looks at the top two cards of their
    library, manifests one of them -- puts it onto the battlefield face down
    as a 2/2 creature through the zone funnel (CR 701.40a, 708.2a) -- and
    puts the other into their graveyard; with one card left, it is that
    card. Which one is manifested is the controller's choice
    (`callbacks.choose_cards`, A35)."""
    from .callbacks import default_card_pick
    game, p = ctx.game, ctx.controller
    top = list(game.players[p].library[:2])
    if not top:
        return Outcome(False, {})
    pick = top[0]
    if len(top) > 1:
        chosen = [c for c in (game.callbacks.choose_cards(ctx, s, top, 1)
                              or ()) if any(c is t for t in top)]
        pick = chosen[0] if chosen else default_card_pick(top, 1)[0]
    cause = f"{getattr(_source_object(ctx), 'name', '') or 'an ability'}: " \
            f"manifest dread"
    if not game.zone_mgr.move_card(game, pick, "library", "battlefield",
                                   cause=cause, controller_override=p,
                                   face_down=True):
        return Outcome(False, {})
    game._handle_permanent_etb(pick, p)
    for other in top:
        if other is not pick and other.zone == "library":
            game.zone_mgr.move_card(game, other, "library", "graveyard",
                                    cause=cause)
    return Outcome(True, {p: (handle_of(pick),)})


execute_keyword_action.supports = (lambda s: _amass_supported(s)
                                   or manifest_dread(s))


# ── CONTINUOUS characteristic changes on a chosen object (layers 4, 6,
#    7c): "target creature becomes a <type> in addition to its other
#    types / gains <keywords> / gets +N/+M until end of turn" ────────────

_CHARACTERISTIC_KINDS = frozenset({ModKind.ADD_TYPES, ModKind.ADD_KEYWORDS,
                                   ModKind.MODIFY_PT})
_CARD_TYPE_NAMES = frozenset(t.value for t in CardType)
_KEYWORD_NAMES = frozenset(k.value for k in Keyword)


def _literal_n(a: Any):
    return (a.n if isinstance(a, Amount) and a.kind is AmountKind.LITERAL
            and a.quantity is None and a.ref is None and a.inner is None
            else None)


def _characteristic_data(m: Modification) -> bool:
    d = dict(m.data)
    if m.kind is ModKind.ADD_TYPES:
        types, subs = d.get("types", ()), d.get("subtypes", ())
        return (not set(d) - {"types", "subtypes"} and bool(types or subs)
                and all(t in _CARD_TYPE_NAMES for t in types)
                and all(isinstance(st, str) and st for st in subs))
    if m.kind is ModKind.ADD_KEYWORDS:
        kws = d.get("keywords", ())
        return (not set(d) - {"keywords"} and bool(kws)
                and all(param is None and kw in _KEYWORD_NAMES
                        for kw, param in kws))
    return (not set(d) - {"power", "toughness"}
            and all(_literal_n(d.get(k)) is not None
                    for k in ("power", "toughness") if k in d)
            and bool(d))


def changes_own_source(s: EffectSpec) -> bool:
    """Does the instruction name its own source ("~ gets +2/+0", "this
    creature gains flying") and no target (unit SG)?"""
    r = s.ref
    return (s.target_slot is None and s.target is None and r is not None
            and r.kind is RefKind.SELF and r.part is RefPart.ALL
            and r.index is None and r.of is None and not r.lki
            and not r.per_actor)


def characteristic_supported(s: EffectSpec) -> bool:
    """A type, keyword or P/T change until end of turn (CR 611.2a/c,
    613.1d/f, 613.4c) on the object one target slot names, or on the
    ability's own source while it is the object the ability came from (CR
    400.7, unit SG): that object only, through the layer system's one-shot
    effects."""
    m = s.payload
    if s.verb is not Verb.CONTINUOUS or not isinstance(m, Modification) \
            or m.kind not in _CHARACTERISTIC_KINDS \
            or not _characteristic_data(m):
        return False
    if s.duration is None or s.duration.kind is not DurationKind.THIS_TURN:
        return False
    req = s.target
    on_target = (s.target_slot is not None and req is not None
                 and req.zone == "battlefield" and req.count_max == 1
                 and req.mode_group is None and s.ref is None)
    if not (on_target or changes_own_source(s)):
        return False
    return (not s.optional and not s.alternatives and s.filter is None
            and s.group is None and s.dest is None and s.amount is None
            and s.subject is None and s.other is None
            and not s.flags and s.chooser is Chooser.CONTROLLER
            and _acts_as_controller(s.actor))


def _characteristic_effects(ctx: Resolution, m: Modification, source: Any,
                            card: Any) -> list:
    from .continuous_effects import (create_pump_spell_effect,
                                     create_type_adding_effect)
    sid = getattr(source, "instance_id", 0) or 0
    name = getattr(source, "name", "") or ""
    d = dict(m.data)
    seq = card.battlefield_entry_seq
    if m.kind is ModKind.ADD_TYPES:
        return create_type_adding_effect(
            sid, name, card.instance_id, seq,
            types={CardType(t) for t in d.get("types", ())},
            subtypes={st[:1].upper() + st[1:] for st in d.get("subtypes", ())})
    if m.kind is ModKind.ADD_KEYWORDS:
        return create_pump_spell_effect(
            sid, name, card.instance_id,
            keyword_grants={Keyword(kw) for kw, _ in d["keywords"]},
            controller=ctx.controller, target_seq=seq)
    return create_pump_spell_effect(
        sid, name, card.instance_id,
        power_bonus=_literal_n(d.get("power")) or 0,
        toughness_bonus=_literal_n(d.get("toughness")) or 0,
        controller=ctx.controller, target_seq=seq)


def _characteristic_recipients(ctx: Resolution, s: EffectSpec,
                               source: Any) -> list:
    """The objects a characteristic change changes: its source while it is
    the object the ability came from (CR 400.7), or each chosen target
    still legal (CR 608.2b)."""
    if changes_own_source(s):
        card = _source_on_battlefield(ctx)
        return [card] if card is not None else []
    slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
    out = []
    for value in slot:
        card = _bind_recipient(ctx, s.target, source, value)
        if card is not None and not isinstance(card, int):
            out.append(card)
    return out


def _characteristic(ctx: Resolution, s: EffectSpec) -> Outcome:
    source = _source_object(ctx)
    changed = []
    for card in _characteristic_recipients(ctx, s, source):
        for effect in _characteristic_effects(ctx, s.payload, source, card):
            ctx.game.continuous_effects.register(effect)
        changed.append(handle_of(card))
    if changed:
        ctx.game.continuous_effects.recalculate(ctx.game)
    if changes_own_source(s):
        _audit_own_source_change(ctx, changed)
    return Outcome(bool(changed), {ctx.controller: tuple(changed)})


def _audit_own_source_change(ctx: Resolution, changed) -> None:
    """CR 400.7, 611.2c, restated from the source card's raw zone and
    battlefield entry against the Handle the ability resolved for: "~"
    names the source exactly while it is on the battlefield as the object
    the ability came from, so the change is made then and only then.
    Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    src = ctx.source
    card = ctx.game.get_card_by_id(src.instance_id) if src is not None \
        else None
    due = (card is not None and card.zone == "battlefield"
           and src.zone == "battlefield"
           and card.battlefield_entry_seq == src.entry_seq)
    rules_audit.check("611.2c/own_source_change", bool(changed) == due,
                      f"{getattr(card, 'name', '?')}: changed "
                      f"{bool(changed)}, the same object {due}",
                      game=ctx.game)


def execute_continuous(ctx: Resolution, s: EffectSpec,
                       actors: Tuple[int, ...]) -> Outcome:
    if characteristic_supported(s):
        return _characteristic(ctx, s)
    return execute_permit(ctx, s, actors)


execute_continuous.supports = (lambda s: _permit_supported(s)
                               or characteristic_supported(s))
# A characteristic change on a target runs in the type-change family (unit
# AT), as a rider of a token or counter instruction in the tokens/counters
# family (unit PO: "Target creature gains your choice of ..."), and in an
# attack or cast trigger (units AK, CT.2, whose targets the carrier picks as
# the trigger is put on the stack); a change of its own source, in an attack
# or cast trigger (unit SG). The pump family's keyword and P/T hosts stay on
# their legacy appliers until that family's switch is proven host by host.
_TARGET_CHANGE_FAMILIES = frozenset({"type_change", FAMILY_TOKENS_COUNTERS,
                                     FAMILY_ATTACK_TRIGGER,
                                     FAMILY_CAST_TRIGGER})
_OWN_SOURCE_CHANGE_FAMILIES = frozenset({FAMILY_ATTACK_TRIGGER,
                                         FAMILY_CAST_TRIGGER})
execute_continuous.allowed_families = (
    lambda s: (_OWN_SOURCE_CHANGE_FAMILIES if changes_own_source(s)
               else _TARGET_CHANGE_FAMILIES)
    if characteristic_supported(s) else None)


# ── SACRIFICE: an edict (family edict, unit ED) ───────────────────────
#
# "<players> sacrifice(s) <N> <permanents> [of their choice]" (CR 701.21a):
# each player the actor names sacrifices N permanents they control that
# match the filter, each chosen by the player who sacrifices it (the
# `choose_sacrifice` callback, the seam a sacrifice cost's choice uses);
# the choices are made in APNAP order and the permanents then leave
# together (CR 101.4). A player with fewer sacrifices every one.

_EDICT_ACTORS = frozenset({SelectorKind.OPPONENTS, SelectorKind.ALL_PLAYERS,
                           SelectorKind.PLAYER})
_CARD_TYPE_VALUES = frozenset(t.value for t in CardType)


def _edict_filter(f: Any) -> bool:
    """A battlefield filter of card types (any of them; none: any
    permanent) and, optionally, token or nontoken."""
    if not isinstance(f, CardFilter) or f.zone != "battlefield":
        return False
    entries = dict(f.as_tuple())
    if not set(entries) <= {"types", "token"}:
        return False
    return set(entries.get("types", ())) <= _CARD_TYPE_VALUES


def mass_sacrifice(s: EffectSpec) -> bool:
    """"<players> sacrifice(s) all <permanents> they control" (CR
    701.21a): no count and no choice -- the description names every
    permanent it admits (the grammar types "all <noun>" as a filter
    subject with no amount, as it does for "destroy all")."""
    subj, f = s.subject, s.filter
    # "all other creatures they control" (other than the ones chosen, or
    # than the source) is another instruction: refused.
    return (s.verb is Verb.SACRIFICE and s.amount is None
            and isinstance(subj, Selector)
            and subj.kind is SelectorKind.FILTER
            and not (isinstance(f, CardFilter) and f.other))


def _sacrifice_supported(s: EffectSpec) -> bool:
    """An edict: the player set or the chosen player sacrifices a printed
    number of filtered permanents of their choice, or every one of them,
    unconditionally."""
    a, actor = s.amount, s.actor
    actor_ok = ((isinstance(actor, Selector) and actor.kind in _EDICT_ACTORS
                 and actor.filter is None)
                or (isinstance(actor, Ref) and actor.kind is RefKind.TARGET))
    counted = (isinstance(a, Amount) and a.kind is AmountKind.LITERAL
               and isinstance(a.n, int) and a.n >= 1 and s.subject is None
               and _edict_filter(s.filter))
    # "all" chooses nothing, so any description the description owner
    # reads names them ("all permanents they control that are one or
    # more colors").
    every = mass_sacrifice(s) and (_edict_filter(s.filter)
                                   or conditions.description_supported(
                                       s.filter))
    return (s.verb is Verb.SACRIFICE and actor_ok
            and s.chooser is Chooser.PARTICIPANT
            and (counted or every)
            and s.target is None and s.target_slot is None
            and s.ref is None and s.payload is None
            and s.dest is None and s.duration is None and s.group is None
            and not s.optional and not s.alternatives and not s.flags)


def edict_victims(game: Any, player: int, f: CardFilter) -> list:
    """The permanents `player` controls that an edict's description admits
    now (`effect_conditions.permanent_described`, CR 613)."""
    return [perm for perm in game.players[player].battlefield
            if conditions.permanent_described(perm, f)]


def _sacrifice(ctx: Resolution, perm: Any) -> None:
    """CR 701.21a: its controller moves it to its owner's graveyard,
    through the zone funnel (a creature dies, CR 700.4)."""
    source = getattr(_source_object(ctx), "name", "an edict")
    ctx.game.zone_mgr.move_card_to_graveyard(
        ctx.game, perm, cause=f"sacrifice ({source})")


def execute_sacrifice(ctx: Resolution, s: EffectSpec,
                      actors: Tuple[int, ...]) -> Outcome:
    if sacrifice_self(s):
        return _sacrifice_self(ctx)
    every = mass_sacrifice(s)
    n = None if every else s.amount.n
    choices = []
    for player in actors:                        # choices in APNAP order
        legal = edict_victims(ctx.game, player, s.filter)
        if every:                                # no choice: every one
            choices.append((player, legal))
            continue
        picks = []
        while legal and len(picks) < n:
            pick = ctx.game.callbacks.choose_sacrifice(ctx.game, player,
                                                       list(legal))
            if pick is None or pick not in legal:
                pick = legal[0]                  # the choice is not optional
            picks.append(pick)
            legal.remove(pick)
        choices.append((player, picks))
    chosen = dict(choices)
    before = _edict_before(ctx, s, actors)
    # Then one simultaneous move (CR 101.4): every replacement that would
    # modify how one of them leaves is decided from the board before any
    # of them has left (CR 614.6, 101.4).
    leaving = [perm for player in actors for perm in chosen[player]]
    with ctx.game.zone_mgr.simultaneous(ctx.game, leaving):
        for perm in leaving:
            _sacrifice(ctx, perm)
    _audit_edict(ctx, s, actors, before)
    return Outcome(any(chosen.values()),
                   {p: tuple(handle_of(c) for c in v)
                    for p, v in chosen.items() if v})


# The description entries the audit restates itself; an edict whose
# description holds any other is left to the description owner.
_EDICT_AUDITED = frozenset({"zone", "types", "token", "classes"})


def _edict_matches(perm: Any, f: CardFilter) -> bool:
    """The audit's restatement of an edict's description from the raw
    printed types of the face that is up (CR 712.8: a transformed permanent
    has only its back face's), the token status and, for "one or more
    colors", the colours the permanent has now (CR 105.2)."""
    types = set(f.types or ())
    t = perm.template
    printed = (t.back_face_types if getattr(perm, "is_transformed", False)
               and t.back_face_types else t.card_types)
    return ((not types or any(x.value in types for x in printed))
            and (f.token is None or bool(perm.is_token) == f.token)
            and ("colored" not in f.classes or bool(perm.colors)))


def _edict_audited(f: CardFilter) -> bool:
    return (set(dict(f.as_tuple())) <= _EDICT_AUDITED
            and f.classes <= {"colored"})


def _edict_before(ctx: Resolution, s: EffectSpec,
                  actors: Tuple[int, ...]) -> dict:
    """Observation only: per named player, the instance ids of the
    permanents the edict could take as it resolves (`_edict_matches`);
    empty while the rules audit is off."""
    from . import rules_audit
    if not rules_audit.enabled() or not _edict_audited(s.filter):
        return {}
    return {p: frozenset((perm.instance_id, perm.battlefield_entry_seq)
                         for perm in ctx.game.players[p].battlefield
                         if _edict_matches(perm, s.filter))
            for p in actors}


def _audit_edict(ctx: Resolution, s: EffectSpec, actors: Tuple[int, ...],
                 before: dict) -> None:
    """CR 701.21a, restated from the battlefield's raw printed types: of the
    permanents each named player controlled that the edict could take, N
    are gone -- every one, with fewer. A permanent that entered during the
    resolution (the token a dying creature's trigger made) is none of
    them. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled() or not _edict_audited(s.filter):
        return
    for player in actors:
        could = before.get(player, frozenset())
        # The same object (CR 400.7): a persist creature that returned is a
        # new one, not a permanent the edict left.
        left = sum(1 for perm in ctx.game.players[player].battlefield
                   if (perm.instance_id, perm.battlefield_entry_seq) in could)
        # "all": none of them may stay. Read from the raw spec, not the
        # executor's predicate.
        want = (0 if s.amount is None
                else max(0, len(could) - s.amount.n))
        rules_audit.check("701.21a/edict", left <= want,
                          f"P{player + 1} still controls {left} of the "
                          f"{len(could)} permanents an edict could take, "
                          f"more than {want}", game=ctx.game)


def sacrifice_self(s: EffectSpec) -> bool:
    """"Sacrifice ~" (CR 701.21a): the ability's controller moves its
    source, while it is still the object the ability came from (CR 400.7),
    from the battlefield to its owner's graveyard."""
    r = s.ref
    return (s.verb is Verb.SACRIFICE and isinstance(r, Ref)
            and r.kind is RefKind.SELF and r.index is None and r.of is None
            and r.n is None and _acts_as_controller(s.actor)
            and s.amount is None and s.target is None
            and s.target_slot is None and s.subject is None
            and s.other is None and s.filter is None and s.group is None
            and s.dest is None and s.duration is None and s.payload is None
            and not s.optional and not s.alternatives and not s.flags
            and s.chooser is Chooser.CONTROLLER)


def _sacrifice_self(ctx: Resolution) -> Outcome:
    card = _source_on_battlefield(ctx)
    if card is None:                 # CR 400.7: a new object, not the source
        return Outcome(False, {})
    h = handle_of(card)
    _sacrifice(ctx, card)
    return Outcome(True, {ctx.controller: (h,)})


execute_sacrifice.supports = (lambda s: _sacrifice_supported(s)
                              or sacrifice_self(s))
# An edict runs only in its own family (unit ED): the removal family's
# other sacrifices (costs) stay with their carriers. Run where the edict
# family and the trigger bodies of the cast and attack carriers run it
# (units ED, ED-T); "sacrifice ~" where the step carrier runs it (unit UP).
execute_sacrifice.allowed_families = lambda s: (
    frozenset({FAMILY_STEP_TRIGGER}) if sacrifice_self(s)
    else frozenset({FAMILY_EDICT, FAMILY_CAST_TRIGGER,
                    FAMILY_ATTACK_TRIGGER}))


# ── Conditions ────────────────────────────────────────────────────────

def evaluate_state(ctx: Resolution, cond: Condition) -> bool:
    return conditions.state_condition_holds(ctx.game, ctx.controller, cond,
                                            source=_source_object(ctx))


evaluate_state.supports = conditions.state_condition_supported


def evaluate_history(ctx: Resolution, cond: Condition) -> bool:
    return conditions.history_condition_holds(ctx.game, ctx.controller, cond)


evaluate_history.supports = conditions.history_condition_supported

# The card types an OBJECT condition's filter may name ("if it was a
# creature card", "... an instant or sorcery card").
_CARD_TYPE_VALUES = frozenset(t.value for t in CardType)


def _object_condition_supported(cond: Condition) -> bool:
    """"If it was a <type> card" / "if you put a <subtype> ... this way":
    the card an earlier instruction of this resolution moved (its RESULT,
    CR 608.2c) has one of the filter's card types and one of its subtypes
    (each where printed). Any other object predicate is refused."""
    r, f = cond.ref, cond.filter
    return (cond.kind is ConditionKind.OBJECT and cond.pred == "is"
            and isinstance(r, Ref) and r.kind is RefKind.RESULT
            and isinstance(r.index, int) and r.part is RefPart.ALL
            and r.n is None and r.of is None and not r.per_actor
            and cond.payer is None and cond.n is None and cond.cost is None
            and not cond.children and isinstance(f, CardFilter)
            and f.zone == "" and bool(f.types or f.subtypes)
            and f.types <= _CARD_TYPE_VALUES
            and dataclasses.replace(f, types=frozenset(),
                                    subtypes=frozenset(), raw="",
                                    zone=CardFilter().zone) == CardFilter())


def _is_named_object(card: Any, f: CardFilter) -> bool:
    t = card.template
    if f.types and not f.types & {ct.value for ct in t.card_types}:
        return False
    return not f.subtypes or bool(
        {st.lower() for st in f.subtypes}
        & {st.lower() for st in (t.subtypes or ())})


def evaluate_object(ctx: Resolution, cond: Condition) -> bool:
    """True when a card the named instruction moved is the filter's kind,
    read from the card where it now is (its characteristics are the same
    there, CR 400.7). An instruction that moved nothing satisfies no "if it
    was"."""
    produced = ctx.results.get(cond.ref.index) or {}
    for handles in produced.values():
        for h in handles:
            card = ctx.game.get_card_by_id(h.instance_id) \
                if isinstance(h, Handle) else None
            if card is not None and _is_named_object(card, cond.filter):
                return True
    return False


evaluate_object.supports = _object_condition_supported


def unless_supported(cond: Condition) -> bool:
    """The "unless" conditions this evaluator offers: "<instruction> unless
    you pay <cost>", a cost the payment owner charges (`optional_costs.
    unless_cost_payable`). The payer must be the printed "you": an unbound
    payer ("unless they pay") names another player, never the
    controller."""
    from .optional_costs import unless_cost_payable
    return (cond.pred == "pays" and cond.ref is None
            and cond.payer is not None and _acts_as_controller(cond.payer)
            and unless_cost_payable(cond.cost))


def evaluate_unless(ctx: Resolution, cond: Condition) -> bool:
    """CR 118.12: "<instruction> unless you pay <cost>" means "you may pay
    <cost>; if you don't, <instruction>". As the instruction is about to
    be performed its payer, the controller, is offered the cost through
    the payment owner (`optional_costs.offer_unless_cost`); True -- the
    instruction happens -- unless it was paid. A cost the payer cannot pay
    is not paid."""
    from .effect_spec import iter_specs
    from .optional_costs import offer_unless_cost
    guarded = next((s for s in iter_specs(ctx.ability.specs)
                    if s.condition is cond), None)
    return not offer_unless_cost(ctx.game, ctx.controller, cond.cost,
                                 _source_object(ctx), guarded)


evaluate_unless.supports = unless_supported


# ── MILL (family card_flow, unit ML) ──────────────────────────────────

def _mill_supported(s: EffectSpec) -> bool:
    """"<Players> mill(s) <N> cards": each player the spec names -- the
    controller, a printed player set, or the player chosen for a target --
    puts that many cards from the top of their library into their graveyard
    (CR 701.17a) through the one mill owner, `GameState.mill`."""
    if s.verb is not Verb.MILL or not _plain_participants(s) or s.flags:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None \
            or s.target is not None or s.target_slot is not None \
            or not _named_players_supported(s.actor):
        return False
    return conditions.amount_supported(s.amount)


def _audit_mill(ctx: Resolution, player: int, before: int, n: int) -> None:
    """CR 701.17a/b, restated from the library's size: a mill of N moves
    min(N, library size) cards out of that player's library. Observation
    only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    left = before - len(ctx.game.players[player].library)
    rules_audit.check(
        "701.17a/mill", left == min(n, before),
        f"{getattr(_source_object(ctx), 'name', '?')}: P{player + 1} milled "
        f"{left} of {n} with {before} in library", game=ctx.game)


def execute_mill(ctx: Resolution, s: EffectSpec,
                 actors: Tuple[int, ...]) -> Outcome:
    n = _amount(ctx, s)
    if n <= 0 or not actors:
        return Outcome(False, {})
    cause = getattr(_source_object(ctx), "name", "")

    def _mill(p):
        before = len(ctx.game.players[p].library)
        cards = ctx.game.mill(p, n, cause=cause)
        _audit_mill(ctx, p, before, n)
        return tuple(handle_of(c) for c in cards)

    milled = {p: _mill(p) for p in actors}
    return Outcome(any(milled.values()), milled)


execute_mill.supports = _mill_supported


# ── PLAYER_COUNTERS (unit EN) ─────────────────────────────────────────

def player_counters_supported(s: EffectSpec) -> bool:
    """"<Players> get(s) <counters>" ("you get {E}{E}", "each opponent
    gets a poison counter", "you get {E} for each creature you control",
    CR 122.1): each acting player the dispatcher binds -- the controller,
    a printed player set, the player chosen for a target, the controller
    of a chosen object, the player the event names -- gets the printed
    counters, of one kind a player carries (`PermanentEffects.
    PLAYER_COUNTER_KINDS`), through the one owner."""
    from .effect_spec import CounterSpec
    from .permanent_effects import PermanentEffects
    p = s.payload
    kinds = tuple(getattr(p, "kinds", ()) or ())
    if s.verb is not Verb.PLAYER_COUNTERS or not isinstance(p, CounterSpec) \
            or p.choice or not kinds or len(set(kinds)) != 1 \
            or kinds[0] not in PermanentEffects.PLAYER_COUNTER_KINDS:
        return False
    if s.optional or s.alternatives or s.flags or s.filter is not None \
            or s.group is not None or s.dest is not None \
            or s.duration is not None or s.chooser is not Chooser.CONTROLLER:
        return False
    if s.subject is not None or s.ref is not None or s.other is not None \
            or s.target is not None or s.target_slot is not None:
        return False
    if not (_named_players_supported(s.actor)
            or names_target_player(s.actor)):
        return False
    return s.amount is None or conditions.amount_supported(s.amount)


def execute_player_counters(ctx: Resolution, s: EffectSpec,
                            actors: Tuple[int, ...]) -> Outcome:
    from .permanent_effects import PermanentEffects
    kind = s.payload.kinds[0]
    per = _amount(ctx, s) if s.amount is not None else 1
    n = len(s.payload.kinds) * per
    if n <= 0 or not actors:
        return Outcome(False, {})
    cause = getattr(_source_object(ctx), "name", "")
    for p in actors:
        before = _player_counter_count(ctx.game.players[p], kind)
        PermanentEffects.give_player_counters(ctx.game, p, kind, n, cause)
        _audit_player_counters(ctx, p, kind, before, n)
    return Outcome(True, {p: (n,) for p in actors})


execute_player_counters.supports = player_counters_supported


def _player_counter_count(player: Any, kind: str) -> int:
    """The audit's read of a player's counters of `kind`, from the raw
    fields."""
    return int(getattr(player, f"{kind}_counters", 0) or 0)


def _audit_player_counters(ctx: Resolution, player: int, kind: str,
                           before: int, n: int) -> None:
    """CR 122.1, restated from the player's raw counter field: a player
    told to get N counters of a kind has N more of them. Observation
    only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    now = _player_counter_count(ctx.game.players[player], kind)
    rules_audit.check(
        "122.1/player_counters", now - before == n,
        f"{getattr(_source_object(ctx), 'name', '?')}: P{player + 1} got "
        f"{now - before} of {n} {kind} counters", game=ctx.game)


# ── ADD_MANA (family card_flow, an enter trigger's mana; unit EM) ─────

# The five colours a "one mana of any color" choice ranges over (CR 105.1).
_MANA_COLORS = ("W", "U", "B", "R", "G")
# The symbols a printed "add" names: the colours and colorless (CR 106.1b).
_MANA_SYMBOLS = frozenset(_MANA_COLORS) | {"C"}


def mana_added(s: EffectSpec) -> bool:
    """"Add {R}{G}." / "Add one mana of any color." (CR 106.1): the mana
    its symbols name, or one mana of a colour its controller chooses, into
    the controller's own pool, unconditionally and with no spending
    restriction. Other shapes (one colour chosen for several mana, a
    combination, a restriction, a mirrored colour) are refused."""
    from .effect_spec import ManaSpec
    p = s.payload
    if s.verb is not Verb.ADD_MANA or not isinstance(p, ManaSpec):
        return False
    if p.restriction or p.choice or p.one_color or p.combination \
            or p.chosen_color or p.mirror is not None or not p.symbols:
        return False
    fixed = all(c in _MANA_SYMBOLS for c in p.symbols)
    any_one = p.any_color and p.symbols == ("*",)
    return ((fixed and not p.any_color) or any_one) \
        and s.amount is None and s.target is None and s.target_slot is None \
        and s.ref is None and s.subject is None and s.other is None \
        and s.duration is None and s.group is None and not s.alternatives \
        and not s.flags and s.condition is None and not s.replaces \
        and _acts_as_controller(s.actor)


def execute_add_mana(ctx: Resolution, s: EffectSpec,
                     actors: Tuple[int, ...]) -> Outcome:
    """The mana goes into the controller's pool, where it stays until the
    step or phase ends (CR 106.4). "One mana of any color" is the
    controller's choice, asked of the colour callback every entry colour
    choice uses (A35). Auditor `106.1/mana_added`."""
    game, player = ctx.game, ctx.game.players[ctx.controller]
    source = _source_object(ctx)
    colors = []
    for sym in s.payload.symbols:
        if sym == "*":
            options = list(_MANA_COLORS)
            pick = game.callbacks.choose_mana_color(game, ctx.controller,
                                                    source, options)
            sym = pick if pick in options else options[0]
        colors.append(sym)
    before = player.mana_pool.total()
    for color in colors:
        player.mana_pool.add(color, 1)
    _audit_mana_added(ctx, before, len(colors))
    game.log.append(
        f"T{game.display_turn} P{ctx.controller + 1}: "
        f"{getattr(source, 'name', '')} adds "
        + "".join("{%s}" % c for c in colors))
    return Outcome(True, {})


execute_add_mana.supports = mana_added
# Proven in the card-flow family only (an enter trigger's mana, A38).
execute_add_mana.allowed_families = lambda s: frozenset({FAMILY_CARD_FLOW})


def _audit_mana_added(ctx: Resolution, before: int, n: int) -> None:
    """CR 106.1, restated from the pool's size: an instruction that adds N
    mana leaves the controller's pool N greater. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    after = ctx.game.players[ctx.controller].mana_pool.total()
    rules_audit.check("106.1/mana_added", after - before == n,
                      f"pool {before} -> {after}, {n} added",
                      game=ctx.game)


# ── Registration ──────────────────────────────────────────────────────

EXECUTORS[Verb.DAMAGE] = execute_damage
EXECUTORS[Verb.LOSE_LIFE] = execute_lose_life
EXECUTORS[Verb.GAIN_LIFE] = execute_gain_life
EXECUTORS[Verb.SURVEIL] = execute_surveil
EXECUTORS[Verb.MOVE] = execute_move
EXECUTORS[Verb.KEYWORD_ACTION] = execute_keyword_action
EXECUTORS[Verb.EXILE] = execute_exile
EXECUTORS[Verb.CONTINUOUS] = execute_continuous
EXECUTORS[Verb.DRAW] = execute_draw
EXECUTORS[Verb.CREATE_TOKEN] = execute_create_token
EXECUTORS[Verb.PUT_COUNTERS] = execute_put_counters
EXECUTORS[Verb.REMOVE_COUNTERS] = execute_remove_counters
EXECUTORS[Verb.SACRIFICE] = execute_sacrifice
EXECUTORS[Verb.MILL] = execute_mill
EXECUTORS[Verb.PLAYER_COUNTERS] = execute_player_counters
EXECUTORS[Verb.ADD_MANA] = execute_add_mana
EXECUTORS[Verb.DISCARD] = execute_discard
EXECUTORS[Verb.REVEAL] = execute_reveal


# ── DESTROY / SEARCH / SHUFFLE (family removal, unit LA) ──────────────

def destroy_supported(s: EffectSpec) -> bool:
    """"Destroy target <permanent>": the permanents chosen for the slot,
    the controller choosing (CR 701.8a)."""
    req = s.target
    return (s.verb is Verb.DESTROY and req is not None
            and s.target_slot is not None and req.zone == "battlefield"
            and req.mode_group is None and not req.max_mana_value_is_x
            and _plain_participants(s) and not s.flags and s.actor is None
            and s.ref is None and s.amount is None and s.subject is None
            and s.other is None)


def _audit_destroyed(ctx: Resolution, perm: Any) -> None:
    """CR 701.8a, restated from the zones: a permanent the destroy owner
    was asked to destroy -- legal and not indestructible -- is no longer on
    the battlefield. Observation only."""
    from . import rules_audit
    if rules_audit.enabled():
        rules_audit.check(
            "701.8a/destroyed",
            all(perm is not p for pl in ctx.game.players
                for p in pl.battlefield),
            f"{getattr(_source_object(ctx), 'name', '?')} left "
            f"{perm.name} on the battlefield", game=ctx.game)


def destroy_each_supported(s: EffectSpec) -> bool:
    """"Destroy each <description>" (CR 701.8a): every permanent the
    description admits as the instruction applies -- its characteristic
    bounds evaluated once (CR 608.2h, `effect_conditions.bound_values`) --
    is destroyed. Every player's permanents are covered, or only the
    instruction's controller's when it names "you control"; a description
    the owner cannot read is refused whole."""
    f, subj = s.filter, s.subject
    return (s.verb is Verb.DESTROY and s.target is None
            and s.target_slot is None and isinstance(f, CardFilter)
            and isinstance(subj, Selector) and subj.kind is SelectorKind.FILTER
            and dict(subj.filter or ()) == dict(f.as_tuple())
            and conditions.description_supported(f, bounds=True)
            and f.controller in ("any", "you")
            and s.ref is None and s.other is None and s.actor is None
            and s.amount is None and s.dest is None and s.payload is None
            and s.duration is None and s.group is None
            and not s.alternatives and not s.flags and not s.optional
            and s.chooser is Chooser.CONTROLLER)


def _destroy_each(ctx: Resolution, s: EffectSpec) -> Outcome:
    """The permanents the description admits, fixed as the instruction
    applies, each destroyed through the destroy owner unless it is
    indestructible (CR 701.8a, 702.12b)."""
    source = _source_object(ctx)
    f = s.filter
    bounds = conditions.bound_values(ctx.game, ctx.controller, f, source,
                                     ctx.source_lki, ctx.x_value)
    players = (range(len(ctx.game.players)) if f.controller == "any"
               else (ctx.controller,))
    covered = [c for p in players for c in ctx.game.players[p].battlefield
               if conditions.permanent_described(c, f, source=source,
                                                 bounds=bounds)]
    # The objects on the battlefield as the instruction applies, for the
    # audit: one that enters while it is performed (a token a death
    # trigger makes) is a new object it never described (CR 400.7).
    from . import rules_audit
    before = ({(c.instance_id, c.battlefield_entry_seq)
               for pl in ctx.game.players for c in pl.battlefield}
              if rules_audit.enabled() else None)
    out = {}
    for perm in covered:
        if perm.zone != "battlefield" \
                or Keyword.INDESTRUCTIBLE in perm.keywords:
            continue
        controller, h = perm.controller, handle_of(perm)
        ctx.game.log.append(
            f"T{ctx.game.display_turn} P{ctx.controller+1}: "
            f"{getattr(source, 'name', '')} destroys {perm.name}")
        ctx.game._permanent_destroyed(perm)
        _audit_destroyed(ctx, perm)
        out.setdefault(controller, []).append(h)
    _audit_destroyed_each(ctx, f, bounds, before)
    return Outcome(bool(out), {p: tuple(v) for p, v in out.items()})


# The description fields `_audit_destroyed_each` restates; a description
# with any other is not audited.
_RESTATED_DESCRIPTION = frozenset({"types", "not_types", "all_types",
                                   "stat_bounds", "controller"})


def _audit_destroyed_each(ctx: Resolution, f: CardFilter,
                          bounds: tuple, before=None) -> None:
    """CR 701.8a, restated from raw fields: after "destroy each <noun>
    [with <characteristic> <op> <value>]", no permanent that was on the
    battlefield as it applied (`before`, the same objects, CR 400.7), is
    not indestructible, has a card type the description names and none it
    excludes, and meets every bound is left on the battlefield. Each bound
    is re-read here -- a printed number, X, or the source's counters, from
    what it last had when it left (CR 608.2h). Observation only."""
    from . import rules_audit
    if not rules_audit.enabled() \
            or not {k for k, _ in f.as_tuple()} <= _RESTATED_DESCRIPTION:
        return
    ops = {"==": lambda a, b: a == b, "<=": lambda a, b: a <= b,
           ">=": lambda a, b: a >= b, "<": lambda a, b: a < b,
           ">": lambda a, b: a > b}
    source = _source_object(ctx)
    want = []
    for stat, op, a in f.stat_bounds:
        q = a.quantity
        if q is None:
            n = ctx.x_value if a.kind is AmountKind.X else a.n
        elif q.ref.lki and ctx.source_lki is not None:
            n = dict(ctx.source_lki.counters).get(q.counter_kind, 0)
        elif source is not None and source.zone == "battlefield":
            n = source.counter_count(q.counter_kind)
        else:
            n = 0
        want.append((stat, op, n))
    players = (range(len(ctx.game.players)) if f.controller == "any"
               else (ctx.controller,))
    left = []
    for p in players:
        for perm in ctx.game.players[p].battlefield:
            if before is not None and (
                    perm.instance_id, perm.battlefield_entry_seq) not in before:
                continue
            types = {t.value for t in perm.effective_card_types}
            if Keyword.INDESTRUCTIBLE in perm.keywords \
                    or (f.types and not types & f.types) \
                    or types & f.not_types or not f.all_types <= types:
                continue
            stats = {"mana_value": perm.template.cmc or 0,
                     "power": perm.power or 0,
                     "toughness": perm.toughness or 0}
            if all(ops[op](stats[stat], n) for stat, op, n in want):
                left.append(perm.name)
    rules_audit.check("701.8a/destroyed_each", not left,
                      f"{left} still on the battlefield after "
                      f"'destroy {f.raw}'", game=ctx.game)


def execute_destroy(ctx: Resolution, s: EffectSpec,
                    actors: Tuple[int, ...]) -> Outcome:
    """Each chosen permanent still a legal target (CR 608.2b) is destroyed
    -- put into its owner's graveyard through the destroy owner (CR
    701.8a) -- unless it is indestructible (CR 702.12b). "Destroy each
    <description>" destroys every permanent the description admits."""
    if s.target_slot is None:
        return _destroy_each(ctx, s)
    source = _source_object(ctx)
    slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) else ()
    out = {}
    for value in slot:
        perm = _bind_recipient(ctx, s.target, source, value)
        if perm is None or isinstance(perm, int) \
                or Keyword.INDESTRUCTIBLE in perm.keywords:
            continue
        controller, h = perm.controller, handle_of(perm)
        ctx.game.log.append(
            f"T{ctx.game.display_turn} P{ctx.controller+1}: "
            f"{getattr(source, 'name', '')} destroys {perm.name}")
        ctx.game._permanent_destroyed(perm)
        _audit_destroyed(ctx, perm)
        out.setdefault(controller, []).append(h)
    return Outcome(bool(out), {p: tuple(v) for p, v in out.items()})


execute_destroy.supports = (lambda s: destroy_supported(s)
                            or destroy_each_supported(s))

_BASIC_LAND_CARD = CardFilter(zone="library", types=frozenset({"land"}),
                              supertypes=frozenset({"basic"}))


def _basic_land_search(s: EffectSpec) -> bool:
    """"<players> search(es) their library for a basic land card": each
    named player finds up to one (CR 701.19a)."""
    a = s.amount
    return (s.verb is Verb.SEARCH and isinstance(s.filter, CardFilter)
            and dataclasses.replace(s.filter, raw="") == _BASIC_LAND_CARD
            and isinstance(a, Amount) and a.kind is AmountKind.LITERAL
            and a.n == 1 and named_searcher(s.actor)
            and s.target is None and s.target_slot is None and s.ref is None
            and s.dest is None and s.payload is None and s.duration is None
            and s.group is None and not s.alternatives and not s.flags
            and s.subject is None and s.chooser is Chooser.CONTROLLER)


# The zones a search for the cards named like an object covers (CR
# 701.19a), and the counts it finds.
_NAMED_SEARCH_ZONES = frozenset({"graveyard", "hand", "library"})
_NAMED_SEARCH_COUNTS = frozenset({AmountKind.ANY_NUMBER, AmountKind.ALL})


def same_name_search(s: EffectSpec) -> bool:
    """"Search <its owner's | its controller's> graveyard, hand, and
    library for <any number of | all> cards with the same name as that
    <object>": the controller searches the zones of the player who owns
    (or controls) the object chosen for the first target, for the cards
    sharing its name (CR 201.2, 701.19a)."""
    f = s.filter
    return (s.verb is Verb.SEARCH and isinstance(f, CardFilter)
            and f.zones and f.zones <= _NAMED_SEARCH_ZONES
            and dataclasses.replace(f, raw="") == CardFilter(
                zone="library", zones=f.zones, owner=f.owner, named=f.named)
            and names_target_player(f.owner)
            and isinstance(f.named, Ref) and f.named.kind is RefKind.TARGET
            and isinstance(f.named.index, int)
            and isinstance(s.amount, Amount)
            and s.amount.kind in _NAMED_SEARCH_COUNTS
            and s.actor is None and s.target is None and s.target_slot is None
            and s.ref is None and s.dest is None and s.payload is None
            and s.duration is None and s.group is None
            and not s.alternatives and not s.flags and not s.optional
            and s.subject is None and s.chooser is Chooser.CONTROLLER)


def search_supported(s: EffectSpec) -> bool:
    return _basic_land_search(s) or same_name_search(s)


# The counts a library search names (unit TU): "a"/"N" cards, "up to N".
_LIBRARY_SEARCH_COUNTS = frozenset({AmountKind.LITERAL, AmountKind.UP_TO})


def library_description(f: Any) -> bool:
    """A description of cards in a library that its one owner reads as it
    reads a permanent's (`effect_conditions.description_supported`, the
    characteristic bounds with it): "a land card", "a creature card with
    mana value 1 or less" (unit TU). A description naming two or more
    subtypes is refused: the owner reads them all as required, and the
    grammar types the union "a Forest or Island card" the same way."""
    return (isinstance(f, CardFilter) and f.zone == "library" and not f.zones
            and len(f.subtypes) <= 1
            and conditions.description_supported(
                dataclasses.replace(f, zone="battlefield"), bounds=True))


def library_search(s: EffectSpec) -> bool:
    """"[You may] search your library for <a | N | up to N> <description>
    card(s) [, reveal it]": the controller looks through their library and
    finds up to that many cards the description admits (CR 701.19a-b),
    the description read by its one owner as it reads a permanent's
    (`effect_conditions.description_supported`, characteristic bounds
    included). The searcher is the controller, whose choice the executor
    asks; "each opponent may search" is refused. A basic-land search keeps
    its own shape (`_basic_land_search`, unit LA)."""
    a = s.amount
    return (s.verb is Verb.SEARCH and library_description(s.filter)
            and isinstance(a, Amount) and a.kind in _LIBRARY_SEARCH_COUNTS
            and isinstance(a.n, int) and a.n >= 1 and a.quantity is None
            and a.ref is None and a.inner is None
            and _acts_as_controller(s.actor)
            and s.flags <= {"reveal", "if_you_do"}
            and s.target is None and s.target_slot is None and s.ref is None
            and s.dest is None and s.payload is None and s.duration is None
            and s.group is None and not s.alternatives and s.subject is None
            and s.other is None and s.chooser is Chooser.CONTROLLER
            and not _basic_land_search(s))


def _quantity_only(f: CardFilter) -> bool:
    """"a card", "two cards": a description stating no quality."""
    return {k for k, _ in f.as_tuple()} - {"raw"} == {"zone"}


def execute_library_search(ctx: Resolution, s: EffectSpec,
                           actors: Tuple[int, ...]) -> Outcome:
    """The controller looks through their library (CR 701.19a) and finds
    the cards it chooses (`callbacks.choose_cards`) among those the
    description admits, at most as many as the instruction names. A search
    for a stated quality may find fewer, even none (CR 701.19b); one for a
    number of cards alone finds that many while the library holds them
    (CR 701.19c). The search is made either way, and counted for the
    watchers of a library search."""
    from .callbacks import default_card_pick
    from .land_manager import LandManager
    game, p = ctx.game, ctx.controller
    g = dataclasses.replace(s.filter, zone="battlefield")
    bounds = conditions.bound_values(game, p, g, _source_object(ctx),
                                     ctx.source_lki, ctx.x_value)
    library = game.players[p].library
    pool = [c for c in library
            if conditions.permanent_described(c, g, None, bounds)]
    LandManager.note_library_search(game, p)
    n = s.amount.n
    found = []
    for c in game.callbacks.choose_cards(ctx, s, pool, n) or ():
        if any(c is x for x in pool) and all(c is not y for y in found):
            found.append(c)
    found = found[:n]
    need = min(n, len(pool)) if _quantity_only(s.filter) else 0
    if len(found) < need:
        rest = [c for c in pool if all(c is not y for y in found)]
        found += default_card_pick(rest, need - len(found))
    _audit_search_found(ctx, s, found, {c.instance_id for c in library})
    shown = ", ".join(c.name for c in found) if "reveal" in s.flags \
        else f"{len(found)} card(s)"
    game.log.append(f"T{game.display_turn} P{p + 1}: searches their library"
                    f" and finds {shown or 'nothing'}")
    return Outcome(True, {p: tuple(handle_of(c) for c in found)})


def _audit_search_found(ctx: Resolution, s: EffectSpec, found: list,
                        library_ids: set) -> None:
    """Rules audit (CR 701.19a-b), restated from the found cards' printed
    fields: a search found distinct cards of its searcher's library, no
    more than it names, each of the card types, supertypes and subtypes
    its description states. Observes only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    f = s.filter
    ok = (len(found) <= s.amount.n
          and len({c.instance_id for c in found}) == len(found))
    for c in found:
        t = c.template
        types = {ct.value for ct in t.card_types}
        supers = {x.value for x in (t.supertypes or ())}
        subs = {str(x).lower() for x in (t.subtypes or ())}
        ok = (ok and c.instance_id in library_ids
              and (not f.types or bool(types & f.types))
              and f.all_types <= types and not types & f.not_types
              and f.supertypes <= supers and not supers & f.not_supertypes
              and f.subtypes <= subs and not subs & f.not_subtypes)
    rules_audit.check(
        "701.19/search_found", ok,
        f"{getattr(_source_object(ctx), 'name', '?')}'s search for "
        f"{f.raw or 'cards'} found {[c.name for c in found]}", game=ctx.game)


def execute_search(ctx: Resolution, s: EffectSpec,
                   actors: Tuple[int, ...]) -> Outcome:
    """Each searcher looks through their library for a basic land card
    and finds the one it chooses (`callbacks.choose_fetch_target`), or none
    when there is none (CR 701.19a-b). The search is made either way."""
    from .cards import Supertype
    from .land_manager import LandManager
    found = []
    for p in actors:
        basics = [c for c in ctx.game.players[p].library
                  if c.template.is_land
                  and Supertype.BASIC in (c.template.supertypes or ())]
        LandManager.note_library_search(ctx.game, p)
        if not basics:
            found.append((p, ()))
            continue
        pick = ctx.game.callbacks.choose_fetch_target(
            ctx.game, p, None, basics, ['W', 'U', 'B', 'R', 'G'])
        if all(pick is not c for c in basics):
            pick = basics[0]
        found.append((p, (handle_of(pick),)))
    return Outcome(bool(actors), dict(found))


def _chosen_object(ctx: Resolution, ref: Ref) -> Any:
    """The object chosen for the target slot `ref` names, wherever it is
    now: the same card as it last existed (CR 608.2h) when an earlier
    instruction moved it."""
    slot = ctx.chosen[ref.index] if ref.index < len(ctx.chosen) else ()
    for v in slot:
        if isinstance(v, Handle):
            return ctx.game.get_card_by_id(v.instance_id)
    return None


def _search_same_name(ctx: Resolution, s: EffectSpec) -> Outcome:
    """The controller searches the named player's zones for the cards
    sharing the chosen object's name and finds them
    (`callbacks.default_search_finds`: every one -- CR 701.19b lets a
    searcher miss cards in a hidden zone, never in a public one). A
    search of the controller's own library is a library search for the
    "whenever a player searches their library" watchers."""
    from .callbacks import default_search_finds
    from .land_manager import LandManager
    f = s.filter
    obj = _chosen_object(ctx, f.named)
    players = target_players(ctx, f.owner)
    if obj is None or len(players) != 1:
        return Outcome(False, {})
    (p,) = players
    name = obj.template.name
    zone_of = ctx.game.players[p]
    pool = [c for z in sorted(f.zones) for c in getattr(zone_of, z)
            if c.template.name == name]
    if "library" in f.zones and p == ctx.controller:
        LandManager.note_library_search(ctx.game, p)
    found = default_search_finds(pool)
    return Outcome(True, {ctx.controller: tuple(handle_of(c)
                                                for c in found)})


def _search_dispatch(ctx: Resolution, s: EffectSpec,
                     actors: Tuple[int, ...]) -> Outcome:
    if same_name_search(s):
        return _search_same_name(ctx, s)
    if library_search(s):
        return execute_library_search(ctx, s, actors)
    return execute_search(ctx, s, actors)


_search_dispatch.supports = lambda s: search_supported(s) or library_search(s)
execute_search.supports = search_supported


def shuffle_supported(s: EffectSpec) -> bool:
    """"[<players>] shuffle(s)" after their search (CR 701.20a); "then
    shuffle" names no player and is the controller's (unit TU)."""
    return (s.verb is Verb.SHUFFLE
            and (s.actor is None or named_searcher(s.actor))
            and s.flags <= {"may_scope"} and s.target is None
            and s.ref is None and s.filter is None and s.amount is None
            and s.dest is None and s.payload is None and s.duration is None
            and s.group is None and not s.alternatives and not s.optional
            and s.subject is None and s.chooser is Chooser.CONTROLLER)


def _took_the_may(ctx: Resolution, s: EffectSpec) -> bool:
    """A "may" covers the instructions after it (`may_scope`, CR
    608.2d): the nearest earlier optional instruction of the same players
    was taken."""
    if "may_scope" not in s.flags:
        return True
    from .effect_spec import iter_specs
    head = None
    for x in iter_specs(ctx.ability.specs):
        if x.seq >= s.seq:
            break
        if x.optional and x.actor == s.actor:
            head = x
    return head is None or bool(ctx.performed.get(head.seq))


# ── FLIP (CR 705) ──────────────────────────────────────────────────────

# A flip's RESULT: the one outcome the flipping player got (CR 705.1).
FLIP_WON = 1
FLIP_LOST = 0
_FLIP_PREDS = {"won": FLIP_WON, "lost": FLIP_LOST}


def flip_supported(s: EffectSpec) -> bool:
    """"[You] flip a coin": the controller flips one coin, once (CR 705.1).
    Another flipper, several coins or flips repeated "until you lose a
    flip" are other actions the grammar refuses."""
    return (s.verb is Verb.FLIP and _acts_as_controller(s.actor)
            and s.target is None and s.target_slot is None
            and s.subject is None and s.ref is None and s.other is None
            and s.filter is None and s.amount is None and s.dest is None
            and s.payload is None and s.duration is None and not s.flags
            and s.group is None and not s.alternatives and not s.replaces
            and s.chooser is Chooser.CONTROLLER)


def execute_flip(ctx: Resolution, s: EffectSpec,
                 actors: Tuple[int, ...]) -> Outcome:
    """The controller flips a coin through the one coin-flip owner
    (`GameState.flip_coin`, the seeded rng); the outcome is the
    instruction's result, which "if you win / lose the flip" reads."""
    won = ctx.game.flip_coin(ctx.controller,
                             getattr(_source_object(ctx), "name", ""))
    return Outcome(True, {ctx.controller: (FLIP_WON if won else FLIP_LOST,)})


execute_flip.supports = flip_supported


def flip_condition_supported(cond: Condition) -> bool:
    """"If you win / lose the flip": the outcome of an earlier flip of
    this ability, its RESULT (CR 705.1)."""
    r = cond.ref
    return (cond.kind is ConditionKind.FLIP and cond.pred in _FLIP_PREDS
            and isinstance(r, Ref) and r.kind is RefKind.RESULT
            and isinstance(r.index, int) and r.part is RefPart.ALL
            and r.n is None and r.of is None and not r.per_actor
            and cond.payer is None and cond.filter is None
            and cond.n is None and cond.cost is None and not cond.children)


def evaluate_flip(ctx: Resolution, cond: Condition) -> bool:
    """Did the controller get the outcome the condition names on the flip
    it reads? A flip that was not performed has no outcome: neither."""
    got = (ctx.results.get(cond.ref.index) or {}).get(ctx.controller, ())
    return bool(got) and got[0] == _FLIP_PREDS[cond.pred]


evaluate_flip.supports = flip_condition_supported


def audit_flip_branches(ctx: Resolution, specs) -> None:
    """CR 705.1, restated from the resolution's raw record: an instruction
    gated on "if you win the flip" was performed only when the flip it
    names came out a win for its controller, and one gated on "if you lose
    the flip" only on a loss. Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    from .effect_spec import iter_specs
    for s in iter_specs(specs):
        c = s.condition
        if c is None or c.kind is not ConditionKind.FLIP \
                or not ctx.performed.get(s.seq):
            continue
        got = (ctx.results.get(getattr(c.ref, "index", None)) or {}).get(
            ctx.controller, ())
        due = (FLIP_WON,) if c.pred == "won" else (FLIP_LOST,)
        rules_audit.check(
            "705.1/flip_outcome_gates", tuple(got) == due,
            f"{getattr(_source_object(ctx), 'name', '?')}: '{s.raw}' was "
            f"performed on a flip that came out {got}", game=ctx.game)


def execute_shuffle(ctx: Resolution, s: EffectSpec,
                    actors: Tuple[int, ...]) -> Outcome:
    """Each named player shuffles their library through the shuffle owner
    (CR 701.20a)."""
    if not _took_the_may(ctx, s):
        return Outcome(False, {})
    for p in actors:
        ctx.game.shuffle_library(p)
    return Outcome(bool(actors), {p: () for p in actors})


execute_shuffle.supports = shuffle_supported

def choose_supported(s: EffectSpec) -> bool:
    """"Choose target <object>": a target chosen as the spell was cast
    (CR 601.2c) that the instructions after it name."""
    return (s.verb is Verb.CHOOSE and s.target is not None
            and isinstance(s.target_slot, int) and s.ref is None
            and s.actor is None and s.filter is None and s.amount is None
            and s.dest is None and s.payload is None and s.duration is None
            and s.group is None and not s.alternatives and not s.flags
            and not s.optional and s.subject is None
            and s.chooser is Chooser.CONTROLLER)


def execute_choose(ctx: Resolution, s: EffectSpec,
                   actors: Tuple[int, ...]) -> Outcome:
    """The object chosen for the slot is the one the later instructions
    name; choosing it changes nothing. (With every target illegal the
    spell does not resolve at all, CR 608.2b, before any executor.)"""
    slot = ctx.chosen[s.target_slot] if s.target_slot < len(ctx.chosen) \
        else ()
    chosen = tuple(v for v in slot if isinstance(v, Handle))
    return Outcome(bool(chosen), {ctx.controller: chosen})


execute_choose.supports = choose_supported

EXECUTORS[Verb.DESTROY] = execute_destroy
EXECUTORS[Verb.SEARCH] = _search_dispatch
EXECUTORS[Verb.SHUFFLE] = execute_shuffle
EXECUTORS[Verb.CHOOSE] = execute_choose
# ... and a mass sacrifice's description is read whole by the description
# owner (`_sacrifice_supported`).
EXECUTOR_DESCRIPTIONS[Verb.SACRIFICE] = conditions.description_supported
EXECUTOR_FILTER_KEYS[Verb.SACRIFICE] = frozenset(
    ("types", combo) for k in (1, 2, 3)
    for combo in itertools.combinations(sorted(_CARD_TYPE_VALUES), k)) | {
    ("token", True), ("token", False)}
# The counters executor evaluates "each [other] creature <you | target
# player> control(s)" itself (unit PO): the controller, or the player
# chosen for the first or second target.
EXECUTOR_FILTER_KEYS[Verb.PUT_COUNTERS] = frozenset(
    [_CREATURE_ENTRY, ("controller", "you"), ("other", True)]
    + [("controller", Ref(RefKind.TARGET, i))
       for i in range(len(("first", "second")))])
# ... and hands any description the description owner reads to it whole
# (unit PF): "each Cat", "each other artifact creature", "each attacking
# creature".
EXECUTOR_DESCRIPTIONS[Verb.PUT_COUNTERS] = conditions.description_supported
# "~ deals N damage to each <description>" (unit MD): any description the
# owner reads (`mass_damage`).
EXECUTOR_DESCRIPTIONS[Verb.DAMAGE] = conditions.description_supported
# "Destroy each <description>": any description the owner reads, its
# characteristic bounds included (`destroy_each_supported`).
EXECUTOR_DESCRIPTIONS[Verb.DESTROY] = (
    lambda f: conditions.description_supported(f, bounds=True))
# ... and reads a graveyard card description itself (`mass_graveyard_exile`).
EXECUTOR_DESCRIPTIONS[Verb.EXILE] = graveyard_description
EXECUTOR_FILTER_KEYS[Verb.EXILE] = frozenset(_LIBRARY_TOP.as_tuple()) | {
    ("owner", _EVENT_PLAYER), ("owner", _DEFENDING_PLAYER)} \
    | frozenset(_YOUR_HAND_ENTRIES)
# A card its player owns outside the game (unit OG): the reveal and the
# permission read the description of the sideboard cards themselves
# (`outside_description`, CR 400.11a).
EXECUTOR_DESCRIPTIONS[Verb.REVEAL] = outside_description
EXECUTOR_DESCRIPTIONS[Verb.CONTINUOUS] = outside_description
# The move executor evaluates "a land card from your hand" itself (unit SP).
EXECUTOR_FILTER_KEYS[Verb.MOVE] = frozenset(_LAND_IN_YOUR_HAND)
# The discard executor evaluates "a card" in its discarder's hand itself
# (unit CT): the hand is the discard's own zone (CR 701.9a).
EXECUTOR_FILTER_KEYS[Verb.DISCARD] = frozenset({("zone", "hand")})
# The search executor evaluates "a basic land card" in the searcher's own
# library itself (unit LA).
EXECUTOR_FILTER_KEYS[Verb.SEARCH] = frozenset(_BASIC_LAND_CARD.as_tuple())
# ... and, for the cards named like a chosen object (unit SX), the zones of
# the player who owns or controls it: its first or second target, read as
# chosen or as it last existed.
_TARGET_REFS = tuple(Ref(RefKind.TARGET, i, lki=lki)
                     for i in range(len(("first", "second")))
                     for lki in (False, True))
EXECUTOR_FILTER_KEYS[Verb.SEARCH] |= frozenset(
    [("zone", "library")]
    + [("zones", tuple(sorted(z)))
       for k in range(len(_NAMED_SEARCH_ZONES))
       for z in itertools.combinations(sorted(_NAMED_SEARCH_ZONES), k + 1)]
    + [("owner", Ref(kind, of=t)) for t in _TARGET_REFS
       for kind in (RefKind.OWNER_OF, RefKind.CONTROLLER_OF)]
    + [("named", t) for t in _TARGET_REFS])
# ... and any library description its one owner reads (unit TU).
EXECUTOR_DESCRIPTIONS[Verb.SEARCH] = library_description
CONDITION_EVALUATORS[ConditionKind.STATE] = evaluate_state
CONDITION_EVALUATORS[ConditionKind.OBJECT] = evaluate_object
CONDITION_EVALUATORS[ConditionKind.HISTORY] = evaluate_history
CONDITION_EVALUATORS[ConditionKind.UNLESS] = evaluate_unless
EXECUTORS[Verb.FLIP] = execute_flip
CONDITION_EVALUATORS[ConditionKind.FLIP] = evaluate_flip


# ── LOSE_GAME / WIN_GAME (CR 104.2b, 104.3c) and PAY (CR 118.12) ───────

def _game_end_supported(s: EffectSpec) -> bool:
    """"<Player> loses / wins the game": the controller, a printed player
    set, the player chosen for a target or the event's player loses (or
    wins) the game (CR 104.3c, 104.2b)."""
    return (s.verb in (Verb.LOSE_GAME, Verb.WIN_GAME)
            and _plain_participants(s) and not s.flags
            and s.subject is None and s.ref is None and s.other is None
            and s.amount is None and _named_players_supported(s.actor))


def execute_game_end(ctx: Resolution, s: EffectSpec,
                     actors: Tuple[int, ...]) -> Outcome:
    """The players the instruction names lose (or win) the game through
    the one owner of an effect-driven game end (`GameState.end_game`)."""
    if not actors:
        return Outcome(False, {})
    cause = getattr(_source_object(ctx), "name", "")
    if s.verb is Verb.LOSE_GAME:
        ctx.game.end_game(losers=actors, cause=cause)
    else:
        ctx.game.end_game(winners=actors, cause=cause)
    _audit_game_end(ctx, s, actors)
    return Outcome(True, {a: () for a in actors})


def _audit_game_end(ctx: Resolution, s: EffectSpec,
                    actors: Tuple[int, ...]) -> None:
    """CR 104.3c / 104.2b, restated from the raw game fields: after an
    effect says a player loses the game, the game is over and that player
    is not its winner; after it says a player wins, no other player is.
    Observation only."""
    from . import rules_audit
    if not rules_audit.enabled():
        return
    g = ctx.game
    if s.verb is Verb.LOSE_GAME:
        ok = g.game_over and g.winner not in actors
    else:
        ok = g.game_over and (g.winner in actors or g.winner is None)
    rules_audit.check(
        "104.3c/effect_ends_the_game", ok,
        f"{getattr(_source_object(ctx), 'name', '?')}: {s.verb.value} for "
        f"{actors}, game_over={g.game_over}, winner={g.winner}", game=g)


execute_game_end.supports = _game_end_supported


def _pay_supported(s: EffectSpec) -> bool:
    """"Pay <cost>. If you don't, <instruction>": the controller is offered
    a cost the payment owner charges (`optional_costs.unless_cost_payable`)
    and the "if you don't" branch runs when it is not paid -- CR 118.12's
    "<instruction> unless you pay <cost>" printed the other way round. A
    payment with no "if you don't" branch, or one that gates an "if you
    do", is another shape."""
    from .optional_costs import unless_cost_payable
    return (s.verb is Verb.PAY and _acts_as_controller(s.actor)
            and bool(s.otherwise) and not s.then and not s.optional
            and not s.flags and not s.alternatives and not s.replaces
            and s.target is None and s.target_slot is None
            and s.subject is None and s.ref is None and s.other is None
            and s.filter is None and s.amount is None and s.dest is None
            and s.duration is None and s.group is None
            and s.chooser is Chooser.CONTROLLER
            and unless_cost_payable(s.payload))


def execute_pay(ctx: Resolution, s: EffectSpec,
                actors: Tuple[int, ...]) -> Outcome:
    """The controller is offered the cost through the one "unless" payment
    owner (`optional_costs.offer_unless_cost`), the declined branch being
    the instruction that then happens; performed iff paid, so the
    sequencer runs the "if you don't" branch exactly when it was not."""
    from .optional_costs import offer_unless_cost
    paid = offer_unless_cost(ctx.game, ctx.controller, s.payload,
                             _source_object(ctx), s.otherwise[0])
    return Outcome(paid, {})


execute_pay.supports = _pay_supported

EXECUTORS[Verb.LOSE_GAME] = execute_game_end
EXECUTORS[Verb.WIN_GAME] = execute_game_end
EXECUTORS[Verb.PAY] = execute_pay
