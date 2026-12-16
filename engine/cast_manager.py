"""
Cast manager — extracted from engine/game_state.py.

Owns spell-casting pre-checks and post-cast trigger fan-out:
- can_cast: full legality check for a spell from hand or graveyard.
  Covers flashback, escape, suspend, Canonist, phase gating, target
  validation, cost reductions (domain/generic/Affinity/delve/Phyrexian),
  evoke/dash/warp/improvise alternatives, colored-mana feasibility
  via MRV greedy, and Blink target gating.
- put_cast_triggers / resolve_storm: storm's cast trigger puts one copy per earlier spell this turn on the stack
  by re-executing the spell's effect for each copy.
- put_cast_triggers / resolve_cascade: cascade's cast trigger exiles until a cheaper spell is
  found, cast it for free (or resolve Living End mass-reanimate),
  bottom remaining in random order.

cast_spell itself will move here in a follow-up commit (Commit 4b).

Methods are static and take game: GameState as the first argument,
matching the manager pattern established in combat_manager.py and
mana_payment.py.
"""
from __future__ import annotations

from itertools import product as _product
from typing import TYPE_CHECKING

from .cards import CardType, Keyword
from .mana_payment import ALL_COLORS
from .stack import StackItem, StackItemType

if TYPE_CHECKING:
    from .cards import CardInstance
    from .game_state import GameState, Phase


def pick_wipe_x_value(game: "GameState", player_idx: int,
                      x_budget: int) -> "tuple[int, float, int]":
    """Engine-side X picker for "destroy each artifact/creature/
    enchantment with mana value ≤ X" spells (Wrath of the Skies pattern).

    Mirrors the logic in `CastManager.cast_spell` lines 987-1035: scores
    each candidate X in [0, x_budget] by `permanent_threat`-weighted
    opp value minus my collateral, then returns the X that maximises
    the net value.

    This function exists as a module-level helper so the AI scoring
    layer (`ai/ev_player.py::_score_spell` X-cost board-wipe gate) can
    consult the SAME picker that the engine uses at resolution time —
    eliminating the AI/engine "what X would I pick / what X did I pick"
    inconsistency flagged in `docs/diagnostics/2026-05-16_wrath_enumeration_gate.md`.

    Args:
        game: GameState — needed to evaluate `permanent_threat`.
        player_idx: int — the controller of the wipe.
        x_budget: int — max X the controller can afford.

    Returns:
        (best_x, best_score, kill_count): the chosen X value, the net
        opp-minus-my permanent_threat value at that X, and the count of
        opponent permanents (creatures + artifacts + enchantments)
        destroyed at that X. Returns (0, 0.0, 0) for non-positive
        x_budget with no zero-MV opp targets.
    """
    # Imported lazily because permanent_threat lives in the AI layer
    # and the engine package must not eagerly depend on it. The
    # function call shape mirrors the inline picker in `cast_spell`.
    from ai.permanent_threat import permanent_threat

    opp = game.players[1 - player_idx]
    me_bf = game.players[player_idx].battlefield

    def _is_wipe_target(c) -> bool:
        return (CardType.CREATURE in c.template.card_types
                or CardType.ARTIFACT in c.template.card_types
                or CardType.ENCHANTMENT in c.template.card_types)

    opp_value_by_cmc: "dict[int, float]" = {}
    opp_count_by_cmc: "dict[int, int]" = {}
    my_value_by_cmc: "dict[int, float]" = {}
    for c in opp.battlefield:
        if _is_wipe_target(c):
            cm = c.template.cmc or 0
            v = permanent_threat(c, opp, game)
            opp_value_by_cmc[cm] = opp_value_by_cmc.get(cm, 0.0) + v
            opp_count_by_cmc[cm] = opp_count_by_cmc.get(cm, 0) + 1
    for c in me_bf:
        if _is_wipe_target(c):
            cm = c.template.cmc or 0
            v = permanent_threat(c, game.players[player_idx], game)
            my_value_by_cmc[cm] = my_value_by_cmc.get(cm, 0.0) + v

    best_score = -1.0  # sentinel: every real X has score ≥ 0 (an empty
    # board scores 0 at X=0; -1.0 ensures the X=0 candidate beats it).
    best_x = 0
    best_kill_count = 0
    for X in range(0, max(0, int(x_budget)) + 1):
        opp_hit = sum(v for cm, v in opp_value_by_cmc.items() if cm <= X)
        my_hit = sum(v for cm, v in my_value_by_cmc.items() if cm <= X)
        score = opp_hit - my_hit
        if score > best_score:
            best_score = score
            best_x = X
            best_kill_count = sum(
                n for cm, n in opp_count_by_cmc.items() if cm <= X
            )

    return best_x, max(0.0, best_score), best_kill_count


def creature_tutor_x_net_value(x: int, delivered_cmc: int) -> int:
    """Net cast value, in mana units, of an X-cost creature tutor cast at
    X=``x`` when the best deliverable target at that X costs
    ``delivered_cmc``.

    Both terms are mana: the delivered creature's headline size proxy is
    its mana value (the same proxy the resolvers rank fetch candidates
    by), and every point of X above it is spent mana buying nothing —
    charged 1:1 because it is literally the same resource.

    This is the value function `pick_creature_tutor_x_value` maximises;
    its argmax is the cheapest X that still delivers the best fetchable
    target (X above the target's cost only subtracts).
    """
    return delivered_cmc - (x - delivered_cmc)


def pick_creature_tutor_x_value(
        game: "GameState", player_idx: int, x_budget: int,
        template) -> "tuple[int, object, object]":
    """Engine-side X picker for "search your library for a creature card
    with mana value X or less, put it onto the battlefield" spells (the
    Green Sun's Zenith shape, `CardTemplate.x_creature_tutor_data`).

    Mirrors `pick_wipe_x_value` above: a module-level helper so the AI
    scoring layer (`ai/ev_player.py::_gate_x_tutor_payoff`) consults the
    SAME picker the engine uses at cast time — the cast EV is conditioned
    on exactly what the chosen X will deliver, and the chosen X is the
    cheapest one that delivers it (never X=4 for a 1-drop).

    Candidate ranking within an X budget matches the resolver: highest
    mana value first, P/T tie-break (several premium targets are 0/0 with
    a characteristic-defining ability).

    Args:
        game: GameState.
        player_idx: controller of the tutor.
        x_budget: max X the controller can afford (after base cost).
        template: the tutor's CardTemplate (color constraint + min_x).

    Returns:
        (best_x, best_target, top_candidate):
        - best_x: the chosen X (0 when nothing is fetchable).
        - best_target: the CardInstance the resolver will deliver at
          best_x, or None when no candidate fits any affordable X.
        - top_candidate: the best fetchable candidate ignoring the
          budget — the library's payoff ceiling, which the AI's
          hold/patience gate compares against best_target.
    """
    from .activated_effects import (default_tutor_rank,
                                    eligible_tutor_targets,
                                    tutor_search_pool)

    spec = getattr(template, 'x_creature_tutor_data', None)
    if not spec:
        return 0, None, None  # not this shape — nothing to price
    player = game.players[player_idx]
    _rank = default_tutor_rank

    # Same predicate and same zone set the resolver searches — the X the
    # AI prices is the X the engine charges for the card it will deliver.
    candidates = eligible_tutor_targets(
        tutor_search_pool(player, spec), spec, x_value=None)
    if not candidates:
        return 0, None, None
    top_candidate = max(candidates, key=_rank)

    min_x = int((template.x_cost_data or {}).get('min_x', 0) or 0)
    best_x = min_x
    best_net: "float | None" = None
    best_target = None
    for X in range(min_x, max(min_x, int(x_budget)) + 1):
        affordable = [c for c in candidates if (c.template.cmc or 0) <= X]
        if not affordable:
            continue
        target = max(affordable, key=_rank)
        net = creature_tutor_x_net_value(X, target.template.cmc or 0)
        # Strict > keeps the LOWEST X among equal nets (cheapest first).
        if best_net is None or net > best_net:
            best_net = net
            best_x = X
            best_target = target
    return best_x, best_target, top_candidate


def pick_converge_x_value(
        game: "GameState", player_idx: int, x_budget: int,
        template) -> "tuple[int, object]":
    """Engine-side X picker for Converge-conditioned target-removal
    spells (the Prismatic Ending shape: "exile/destroy target nonland
    permanent if its mana value is <= the number of colors of mana spent
    to cast this spell").

    Mirrors `pick_wipe_x_value` / `pick_creature_tutor_x_value`: a
    module-level helper so the AI's proactive-cast gate
    (`ai.ev_player.EVPlayer._has_high_threat_target`) consults the SAME
    picker the engine uses at cast time. The naive fallback every other
    X-cost spell uses — "pay the maximum affordable mana" — is actively
    wrong here: Converge's ceiling is capped by distinct colors spent
    (`card_effects.converge_reachable_max_mv`, capped at 5), so pouring
    in more generic mana never reaches a target beyond what the
    manabase's color diversity allows, and can pay for an X that
    reaches nothing at all.

    Args:
        game: GameState.
        player_idx: controller of the spell.
        x_budget: max X the controller can afford (ignored beyond the
          colors-of-mana ceiling — Converge never benefits from more).
        template: the spell's CardTemplate.

    Returns:
        (best_x, best_target): best_x is the cheapest mana spend that
        reaches best_target's mana value (0 when no target exists at
        all colors_spent counts); best_target is the highest-mana-value
        legal permanent this manabase's color diversity can actually
        reach, or None when nothing on the battlefield is reachable —
        the caller should decline to cast rather than pay for a
        guaranteed whiff.
    """
    from .card_effects import _removal_legal_pool, converge_reachable_max_mv

    # The printed pips are paid before X is chosen: the colours already
    # spent on this cast (`game._last_colors_spent`) count toward the
    # reach, or the picker undercounts by every colour a now-tapped
    # source just paid.
    max_mv = converge_reachable_max_mv(
        game, player_idx,
        already_spent=set(getattr(game, '_last_colors_spent', set())))
    legal = _removal_legal_pool(game, player_idx, "opponent",
                                frozenset({"permanent_nonland"}))
    reachable = [c for c in legal.values() if (c.template.cmc or 0) <= max_mv]
    if not reachable:
        return 0, None

    best_target = max(reachable, key=lambda c: c.template.cmc or 0)
    needed_colors = int(best_target.template.cmc or 0)
    best_x = max(0, min(needed_colors, int(x_budget)))
    return best_x, best_target


def _audit_cast_limit(game: "GameState", player_idx: int, card) -> None:
    """Rules audit (CR 101.2), restated from raw fields -- each permanent's
    typed static hosts and its legacy cap tag, the spell's printed types
    and subtypes, and the player's record of the spells cast this turn --
    not from the layer or the read path: no spell is cast beyond a
    turn-scoped cap ("<players> can't cast more than N <filter> spells each
    turn") that covers its caster and names it. A cap under a condition is
    not restated. Observes only."""
    from .effect_model import ModKind, SelectorKind
    from .effect_spec import AmountKind, HostKind, Verb, iter_specs
    from .rules_audit import check

    def names(f, types, subtypes):
        return (f is None or (f == "noncreature" and "creature" not in types)
                or (f == "nonartifact" and "artifact" not in types)
                or (f == "non_phyrexian" and "phyrexian" not in subtypes))

    def kinds_of(t):
        return ({ct.value for ct in t.card_types},
                {str(st).lower() for st in t.subtypes or ()})

    caps = []
    for controller, p in enumerate(game.players):
        for perm in p.battlefield:
            if "canonist_active" in perm.instance_tags:
                caps.append((None, "nonartifact", 1, perm.name))
            faces = perm.template.effects.faces
            face = faces[1] if perm.is_transformed and len(faces) > 1 \
                else (faces[0] if faces else ())
            for host in face:
                if host.kind is not HostKind.STATIC:
                    continue
                for s in iter_specs(host.specs):
                    mod = s.payload
                    n = getattr(mod, "get", lambda k: None)("max")
                    who = getattr(s.subject, "kind", None)
                    if s.verb is not Verb.CONTINUOUS or s.condition is not None \
                            or getattr(mod, "kind", None) is not ModKind.LIMIT \
                            or mod.action != "cast" or s.residue \
                            or getattr(n, "kind", None) is not AmountKind.LITERAL:
                        continue
                    covers = (who is SelectorKind.ALL_PLAYERS
                              or (who is SelectorKind.PLAYER
                                  and controller == player_idx)
                              or (who is SelectorKind.OPPONENTS
                                  and controller != player_idx))
                    if covers:
                        caps.append((who, mod.get("filter"), n.n, perm.name))
    types, subtypes = kinds_of(card.template)
    cast = game.players[player_idx].spells_cast_this_turn_kinds
    for _who, f, n, source in caps:
        if not names(f, types, subtypes):
            continue
        count = sum(1 for t, st in cast if names(f, t, st))
        check("101.2/cast_limit", count < n,
              f"{card.name} cast by P{player_idx + 1} after {count} such "
              f"spell(s) this turn under {source}'s cap of {n}", game=game)


def _audit_cast_timing(game: "GameState", player_idx: int, card) -> None:
    """Rules audit (CR 101.2, 307.1), restated from the battlefield's
    printed statics -- each permanent's parsed specs on the face it shows,
    not the rule-effect read path: no spell is cast while a printed
    restriction on when players may cast covers its caster. Observes only."""
    from .effect_model import ModKind, SelectorKind
    from .effect_spec import ConditionKind, HostKind, Verb, iter_specs
    from .game_state import Phase
    from .rules_audit import check
    sorcery_timing = (game.active_player == player_idx and game.stack.is_empty
                      and game.current_phase in (Phase.MAIN1, Phase.MAIN2))
    for owner in game.players:
        for perm in owner.battlefield:
            faces = perm.template.effects.faces
            face = 1 if perm.is_transformed and len(faces) > 1 else 0
            for host in (faces[face] if faces else ()):
                if host.kind is not HostKind.STATIC:
                    continue
                for s in iter_specs(host.specs):
                    mod = s.payload
                    if s.verb is not Verb.CONTINUOUS or \
                            getattr(mod, "kind", None) is not ModKind.PROHIBIT:
                        continue
                    who = getattr(s.subject, "kind", None)
                    if not (who is SelectorKind.ALL_PLAYERS or (
                            who is SelectorKind.OPPONENTS
                            and player_idx != perm.controller)):
                        continue
                    cond = s.condition
                    if cond is not None and (
                            cond.kind is not ConditionKind.TURN
                            or (cond.pred == "your_turn")
                            != (game.active_player == perm.controller)):
                        continue
                    acts = set(mod.get("actions") or (mod.action,))
                    broken = (("cast" in acts and mod.get("filter") == "spells")
                              or ("cast_outside_sorcery_timing" in acts
                                  and not sorcery_timing)
                              or ("cast_outside_own_turn" in acts
                                  and game.active_player != player_idx))
                    check("101.2/cast_timing", not broken,
                          f"{card.name} cast by P{player_idx+1} against "
                          f"{perm.name}'s printed restriction", game=game)


def printed_flashback(template) -> bool:
    """CR 702.33a: the card prints Flashback, for a mana cost or for a
    sacrifice (Lava Dart). The card's own ability: it never ends."""
    return (getattr(template, "flashback_cost", None) is not None
            or getattr(template, "flashback_sacrifice_subtype", None)
            is not None)


def grant_flashback(game: "GameState", card) -> None:
    """`card` gains flashback until end of turn (CR 611.2a): it has
    flashback now, and the grant records the turn it was made. The one
    owner every "gains flashback until end of turn" effect goes through."""
    card.has_flashback = True
    card.flashback_granted_turn = game.turn_number


def end_flashback_grant(card) -> None:
    """`card`'s granted flashback ends; a printed one stays (CR 702.33a)."""
    if getattr(card, "flashback_granted_turn", None) is None:
        return
    card.flashback_granted_turn = None
    card.has_flashback = printed_flashback(card.template)


def end_flashback_grants(game: "GameState") -> None:
    """CR 514.2: every flashback granted "until end of turn" ends in the
    cleanup step. A granted card sits in a graveyard: a zone change ended
    the grant of any card that left one (CR 400.7)."""
    for player in game.players:
        for card in player.graveyard:
            end_flashback_grant(card)


def _audit_flashback_grant(game: "GameState", card) -> None:
    """Rules audit (CR 611.2a, 702.33a), restated from the raw fields: a
    card cast with flashback prints it or was granted it this turn.
    Observation only."""
    from .rules_audit import enabled as _audit_on, check as _audit_check
    if not _audit_on():
        return
    granted = getattr(card, "flashback_granted_turn", None)
    _audit_check("611.2a/flashback_grant",
                 printed_flashback(card.template)
                 or granted == game.turn_number,
                 f"{card.name} cast with flashback granted on turn "
                 f"{granted}, now turn {game.turn_number}", game=game)


def _raw_fits(obj, req, caster=None) -> bool:
    """A requirement's raw fields admit this object: it lies in the
    requirement's zone, has one of its type words, is within its printed
    mana-value bound, and meets the qualifiers its printed phrase reads --
    no basic land for "nonbasic" / "other than a basic land", the named
    controller for "you control" / "an opponent controls" (CR 115.1). The
    auditors' restatement, independent of the legality owner's
    predicate."""
    zone = "battlefield" if req.zone == "any" else req.zone
    if obj.zone != zone:
        return False
    from .cards import Supertype
    phrase = req.raw_phrase or ""
    if ("nonbasic" in phrase or "other than a basic land" in phrase) and \
            Supertype.BASIC in (obj.template.supertypes or ()):
        return False
    if caster is not None and obj.zone == "battlefield" and (
            (phrase.endswith(" you control") and obj.controller != caster)
            or (phrase.endswith(" an opponent controls")
                and obj.controller == caster)):
        return False
    # A permanent's types are those of the face it shows (CR 712.8); a
    # card in any other zone has its printed front face's.
    printed = {ct.value for ct in (obj.effective_card_types
                                   if obj.zone == "battlefield"
                                   else obj.template.card_types)}
    words = set(req.types)
    typed = ("card" in words or "permanent" in words
             or ("permanent_nonland" in words and "land" not in printed)
             or ("any" in words and printed & {"creature", "planeswalker"})
             or bool(printed & words))
    bound = req.max_mana_value
    return typed and (bound is None or (obj.template.cmc or 0) <= bound)


def _audit_targets_admitted(game: "GameState", card, targets,
                            caster: int) -> None:
    """Rules audit (CR 601.2c), restated from the requirements' raw fields
    -- zone, type words and printed mana-value bound -- not from the
    legality owner's predicate: every object an instant or sorcery is cast
    at lies in the zone of one of its requirements, has one of that
    requirement's types, is within its printed bound and meets its printed
    qualifiers -- "you control" naming the caster, who controls a spell
    cast under another player's permission (CR 108.4). Observes only."""
    from .rules_audit import check
    from .target_solver import parse
    t = card.template
    if not (t.is_instant or t.is_sorcery):
        return
    reqs = parse(t.oracle_text or "")
    if not reqs:
        return
    for tid in targets or ():
        obj = game.get_card_by_id(tid) if isinstance(tid, int) and tid > 0 \
            else None
        if obj is None or obj.zone == "stack":
            continue
        check("601.2c/cast_target_admitted",
              any(_raw_fits(obj, r, caster) for r in reqs),
              f"{card.name} cast at {obj.name} ({obj.zone}), which no "
              f"requirement of it admits", game=game)


def _audit_spell_targets_mana_value(game: "GameState", card, targets) -> None:
    """Rules audit (CR 115.1, 601.2c, 202.3e), restated from the raw fields
    -- the printed mana value, the cost's X pips and the X chosen for the
    spell, and the requirement's printed bound -- not from the legality
    owner's predicate: a spell an instant or sorcery is cast at, under
    requirements that each print a mana-value qualifier, has a mana value
    on the stack (X included) that one of those qualifiers admits. A bound
    of X is the caster's choice and is not restated. Observes only."""
    from .rules_audit import check
    from .stack import StackItemType
    from .target_solver import parse
    t = card.template
    if not (t.is_instant or t.is_sorcery):
        return
    reqs = [r for r in parse(t.oracle_text or "") if r.zone == "stack"]
    if not reqs or any(r.mana_value_bound is None for r in reqs):
        return
    for tid in targets or ():
        if not isinstance(tid, int) or isinstance(tid, bool) or tid <= 0:
            continue
        item = next((i for i in game.stack.items
                     if i.item_type == StackItemType.SPELL
                     and i.source.instance_id == tid), None)
        if item is None:
            continue
        st = item.source.template
        x_pips = getattr(st.mana_cost, "x_count", 0) if st.mana_cost else 0
        mv = (st.cmc or 0) + x_pips * max(0, item.x_value or 0)
        fits = False
        for r in reqs:
            op, of, n = r.mana_value_bound
            if of == "x":
                fits = True
                break
            if of == "controller_graveyard":
                n = len(game.players[item.controller].graveyard)
            if (op == "==" and mv == n) or (op == "<=" and mv <= n) \
                    or (op == ">=" and mv >= n):
                fits = True
                break
        check("202.3e/spell_target_mana_value", fits,
              f"{card.name} cast at {item.source.name} (mana value {mv} on "
              f"the stack), which none of its mana-value bounds admits",
              game=game)


def _audit_cascade_triggers_on_cast(game: "GameState", card) -> None:
    """Rules audit (CR 702.85a, 603.3), restated from the stack's raw items
    and the card's printed keywords: a spell with cascade, once cast, has
    its cascade trigger -- a triggered ability whose source is the card --
    on the stack, above the spell while the spell is still there.
    Observes only."""
    from .rules_audit import check
    if Keyword.CASCADE not in card.template.keywords:
        return
    items = game.stack.items
    trig = [k for k, i in enumerate(items)
            if i.source is card and i.item_type == StackItemType.TRIGGERED_ABILITY]
    spell = [k for k, i in enumerate(items)
             if i.source is card and i.item_type == StackItemType.SPELL]
    check("702.85a/cascade_triggers_on_cast",
          bool(trig) and (not spell or max(trig) > max(spell)),
          f"{card.name} was cast without its cascade trigger above it",
          game=game)


def _audit_madness_cast(game: "GameState", card) -> None:
    """Rules audit (CR 702.35b, 608.2, 608.2g), restated from the object
    resolving: a card is cast for its madness cost only while its own
    madness trigger -- a triggered ability whose source is the card -- is
    resolving, never inside the discard or in the middle of another
    resolution. Observes only."""
    from .rules_audit import check, enabled
    if not enabled():
        return
    resolving = getattr(game, "_resolving_item", None)
    check("702.35b/madness_cast_on_trigger_resolution",
          resolving is not None
          and resolving.item_type == StackItemType.TRIGGERED_ABILITY
          and resolving.source is card
          and resolving.description == "madness",
          f"{card.name} was cast for its madness cost while "
          f"{getattr(resolving, 'description', None) or getattr(getattr(resolving, 'source', None), 'name', None)!r}"
          f" resolved", game=game)


def _audit_cast_trigger_pass(game: "GameState", card) -> None:
    """CR 601.2i, 603.3, restated from the cast's own count: the cast that
    just happened (the storm count it raised) ran the cast-trigger pass,
    whether or not a cast-triggered counter countered it. Observation only."""
    from .rules_audit import enabled, check
    if not enabled():
        return
    ran = getattr(card, "_cast_triggers_passed", None)
    check("603.3/cast_triggers_on_every_cast",
          ran == getattr(game, "_global_storm_count", 0),
          f"{card.name}: cast #{getattr(game, '_global_storm_count', 0)} "
          f"set off no cast-trigger pass", game=game)


def _audit_cast_counter(game: "GameState", card, stack_item) -> None:
    """Rules audit (CR 603.2, 701.6, 202.3e), restated from the raw fields
    -- each battlefield permanent's printed cast counter, its controller and
    charge counters, the spell's printed types, its mana value on the stack
    from the printed cost and the X chosen, and the cast's recorded mana
    spent -- not from `cast_counters`: a spell cast while a permanent's
    counter names it is not left on the stack. A "once each turn" counter
    is not restated. Observes only."""
    from .rules_audit import check, enabled
    if not enabled():
        return
    from .cards import CardType
    t = card.template
    x_pips = getattr(t.mana_cost, "x_count", 0) if t.mana_cost else 0
    mv = (t.cmc or 0) + x_pips * max(0, stack_item.x_value or 0)
    types = set(t.card_types)
    coloured = bool(set(stack_item.colors_spent or ()) & set("WUBRG"))
    covering = []
    for p in game.players:
        for perm in p.battlefield:
            cc = getattr(perm.template, "cast_counter", None)
            if cc is None or cc[3]:
                continue
            who, kind, condition, _once = cc
            if who == "opponent" and perm.controller == stack_item.controller:
                continue
            if (kind == "noncreature" and CardType.CREATURE in types) or (
                    kind == "artifact_instant_sorcery" and not types & {
                        CardType.ARTIFACT, CardType.INSTANT,
                        CardType.SORCERY}) or (
                    kind == "mana_value_equals_charge"
                    and perm.other_counters.get("charge", 0) != mv):
                continue
            if (condition == "no_mana_spent" and stack_item.mana_spent) or (
                    condition == "no_colored_mana_spent" and coloured):
                continue
            covering.append(perm.name)
    if covering:
        from .spell_resolution import uncounterable_restated
        check("603.2/cast_counter",
              uncounterable_restated(game, stack_item.controller, card)
              or not any(i is stack_item for i in game.stack.items),
              f"{card.name} left on the stack under {covering}", game=game)


def _audit_targets_color(game: "GameState", card, targets) -> None:
    """Rules audit (CR 115.1, 601.2c, 105.2), restated from the raw fields
    -- the requirement's printed colour qualifier and each chosen target's
    colour fields (a colour-setting effect's colours, else the face that is
    up, else the printed colours) -- not from the legality owner's
    predicate: an instant or sorcery whose every requirement prints a
    colour qualifier is cast only at objects whose colours one of those
    qualifiers admits. Observes only."""
    from .rules_audit import check
    from .stack import StackItemType
    from .target_solver import parse
    t = card.template
    if not (t.is_instant or t.is_sorcery):
        return
    reqs = parse(t.oracle_text or "")
    if not reqs or any(r.color_bound is None for r in reqs):
        return
    for tid in targets or ():
        if not isinstance(tid, int) or isinstance(tid, bool) or tid <= 0:
            continue
        item = next((i for i in game.stack.items
                     if i.item_type == StackItemType.SPELL
                     and i.source.instance_id == tid), None)
        obj = item.source if item is not None else game.get_card_by_id(tid)
        if obj is None:
            continue
        if obj.cem_colors_set is not None:
            shown = set(obj.cem_colors_set)
        elif obj.is_transformed and obj.template.back_face_colors is not None:
            shown = set(obj.template.back_face_colors)
        else:
            shown = set(obj.template.colors)
        letters = {c.value for c in shown} & set("WUBRG")
        fits = False
        for r in reqs:
            op, letter = r.color_bound
            fits = {"is": letter in letters, "non": letter not in letters,
                    "colorless": not letters, "colored": bool(letters),
                    "monocolored": len(letters) == 1,
                    "multicolored": len(letters) >= 2}[op]
            if fits:
                break
        check("115.1/target_color_qualifier", fits,
              f"{card.name} cast at {obj.name} (colours "
              f"{''.join(sorted(letters)) or 'none'}), which none of its "
              f"colour qualifiers admits", game=game)


def _audit_cascade_hit_cast(game: "GameState", controller: int, exiled,
                            rest, below, cast_before: int) -> None:
    """Rules audit (CR 702.85a, 117.3b), restated from the zones, the
    library order, the caster's cast count and the stack's raw items: when
    a cascade trigger has resolved, no card it exiled is in a hand; the
    ones not cast are the bottom of the library; the cast count rose by one
    exactly when the hit was cast; and every object that was below the
    trigger is still on the stack -- nothing resolved inside it, before a
    player held priority. A hit that was cast is wherever the stack put it:
    a lock counters it as it is cast, and a graveyard replacement may exile
    it again (CR 614.6). Observes only."""
    from .rules_audit import check
    player = game.players[controller]
    lib = player.library
    bottom = lib[len(lib) - len(rest):] if rest else []
    hit_cast = len(exiled) > len(rest)
    ok = (all(c.zone != "hand" for c in exiled)
          and all(any(c is b for b in bottom) for c in rest)
          and player.spells_cast_this_turn - cast_before == int(hit_cast)
          and all(any(i is j for j in game.stack.items) for i in below))
    check("702.85a/cascade_hit_cast", ok,
          f"cascade by P{controller + 1}: {len(exiled)} exiled, "
          f"{len(rest)} to the bottom, casts {cast_before} -> "
          f"{player.spells_cast_this_turn}, {len(below)} object(s) below",
          game=game)


def _audit_required_targets_chosen(game: "GameState", card, targets) -> None:
    """Rules audit (CR 601.2c), restated from the requirements' raw fields,
    not from the legality owner's predicate: an instant or sorcery is cast
    with, for each requirement it has whatever is chosen (not "up to" or
    optional, not a mode's), at least that requirement's count of chosen
    targets -- objects its raw fields admit, or player markers when it
    names a player. Observes only."""
    from .rules_audit import check
    from .target_solver import parse
    t = card.template
    if not (t.is_instant or t.is_sorcery):
        return
    chosen = list(targets or ())
    objects = [game.get_card_by_id(tid) for tid in chosen
               if isinstance(tid, int) and tid > 0]
    markers = {tid for tid in chosen if isinstance(tid, int) and tid < 0}
    for req in parse(t.oracle_text or ""):
        if req.is_optional or req.mode_group is not None \
                or req.count_min <= 0:
            continue
        named = len({id(o) for o in objects if o is not None and (
            (req.zone == "stack" and o.zone == "stack")
            or _raw_fits(o, req))})
        if set(req.types) & {"any", "player"}:
            named += len(markers)
        check("601.2c/required_targets_chosen", named >= req.count_min,
              f"{card.name} cast with {named} of the {req.count_min} "
              f"target(s) '{req.raw_phrase}' requires", game=game)


class CastManager:
    """Cast-time legality + special-case handlers. Stateless."""

    @staticmethod
    def affordable_x(game: "GameState", player_idx: int, template) -> "int | None":
        """The largest X the controller can pay for an X-cost spell right
        now: (castable capacity − the cost's fixed part) // X-pip count.
        None for a spell with no {X}. ONE formula shared by cast-time
        target legality (CR 601.2b/c — X is chosen before targets, so it
        bounds any "mana value X or less" target) and the AI's target
        choice, so the target the AI prices is one the engine will accept."""
        x_info = getattr(template, 'x_cost_data', None)
        if not x_info:
            return None
        player = game.players[player_idx]
        capacity = (player.untapped_mana_capacity()
                    + player.mana_pool.total()
                    + player._tron_mana_bonus())
        mult = max(1, int(x_info.get('multiplier', 1) or 1))
        return max(0, (capacity - (template.cmc or 0)) // mult)

    @staticmethod
    def targets_admitted(game: "GameState", player_idx: int,
                         card: "CardInstance", targets) -> bool:
        """CR 601.2c: is every chosen target a legal choice for one of
        the instant's or sorcery's target requirements (the legality owner,
        `target_solver.target_admitted`, with the X the caster can pay)? A
        spell the legality owner types no requirement for, and a permanent
        spell (whose targets are its enter trigger's, chosen as it enters),
        keep their targets."""
        requirements = CastManager.spell_requirements(card)
        if not requirements:
            return True
        from .target_solver import target_admitted
        x_ceiling = CastManager.x_reach(game, player_idx, card)
        return all(target_admitted(game, player_idx, requirements, t,
                                   exclude=card, x_ceiling=x_ceiling,
                                   source=card)
                   for t in targets)

    @staticmethod
    def spell_requirements(card: "CardInstance") -> list:
        """The target requirements an instant or sorcery announces as it is
        cast (the legality owner's parse); none for a permanent spell, whose
        targets are its enter trigger's, chosen as it enters."""
        template = card.template
        if not (template.is_instant or template.is_sorcery):
            return []
        from .target_solver import parse as _parse_targets
        return _parse_targets(template.oracle_text or "")

    @staticmethod
    def targets_allow_cast(game: "GameState", player_idx: int,
                           card: "CardInstance",
                           x_ceiling: "int | None" = None) -> "list | None":
        """CR 601.2c, 700.2a: the target requirements an instant or sorcery
        is cast under (`spell_requirements`, a modal spell's held to the
        modes chosen, `modal_spell.required_targets`), when its targets let
        it be cast now. Each target it requires has a legal choice, and a
        modal spell has as many modes its controller may choose as its
        header asks for (`modal_spell.castable`). None when they do not."""
        from .target_solver import has_legal_target_for_spell
        from . import modal_spell
        template = card.template
        requirements = modal_spell.required_targets(
            template, CastManager.spell_requirements(card))
        if not has_legal_target_for_spell(game, player_idx, requirements,
                                          exclude=card, x_ceiling=x_ceiling,
                                          source=card):
            return None
        if modal_spell.in_scope(template) and not modal_spell.castable(
                game, card, player_idx, x_ceiling):
            return None
        return requirements

    @staticmethod
    def x_reach(game: "GameState", player_idx: int,
                card: "CardInstance") -> "int | None":
        """The X a spell's targets are chosen within (CR 601.2b: X is chosen
        before targets): the X a spell already on the stack was cast with,
        else the X its caster can pay."""
        x_ceiling = next((item.x_value for item in game.stack.items
                          if item.source is card), None)
        if x_ceiling is None:
            x_ceiling = CastManager.affordable_x(game, player_idx,
                                                 card.template)
        return x_ceiling

    @staticmethod
    def required_targets_chosen(game: "GameState", player_idx: int,
                                card: "CardInstance", targets) -> bool:
        """CR 601.2c: is every target the instant or sorcery requires among
        the chosen ones (`target_solver.required_targets_chosen`)? A spell
        the legality owner types no requirement for, and a permanent spell,
        require none at cast. A modal spell's chosen targets also open as
        many modes as its header asks for (CR 601.2b, 700.2a;
        `modal_spell.modes_choosable`)."""
        from . import modal_spell
        if modal_spell.in_scope(card.template) and \
                not modal_spell.modes_choosable(game, card, player_idx,
                                                targets or []):
            return False
        requirements = CastManager.spell_requirements(card)
        if not requirements:
            return True
        from .target_solver import required_targets_chosen
        return required_targets_chosen(
            game, player_idx, requirements, targets or [], exclude=card,
            x_ceiling=CastManager.x_reach(game, player_idx, card),
            source=card)

    @staticmethod
    def announced_targets(game: "GameState", player_idx: int,
                          card: "CardInstance", targets) -> "list | None":
        """The targets a spell is cast with (CR 601.2c). A target the
        casting path left unchosen is asked of the caster
        (`GameCallbacks.choose_cast_targets`), whose answer is the whole
        announcement. None when the announcement leaves a required target
        unchosen or names a choice no requirement admits: the spell is not
        cast."""
        targets = list(targets or [])
        if CastManager.required_targets_chosen(game, player_idx, card,
                                               targets):
            return targets
        asked = list(game.callbacks.choose_cast_targets(
            game, player_idx, card, CastManager.spell_requirements(card),
            CastManager.x_reach(game, player_idx, card)) or [])
        if CastManager.targets_admitted(game, player_idx, card, asked) and \
                CastManager.required_targets_chosen(game, player_idx, card,
                                                    asked):
            return asked
        return None

    @staticmethod
    def _audit_from_outside_the_game(game, player_idx: int, card) -> None:
        """CR 400.11a-b, 601.2a, restated from raw fields: a card cast from
        outside the game is one its caster owns in its sideboard, and a
        stored permission over the sideboard names it with a play left.
        Observation only."""
        from .rules_audit import enabled as _on, check as _check
        if not _on():
            return
        from .effect_model import ModKind
        named = any(
            e.modification.kind is ModKind.PERMIT
            and dict(e.modification.data).get("zone") == "sideboard"
            and card.instance_id in (dict(e.modification.data).get("objects")
                                     or ())
            and dict(e.modification.data).get("plays", 1) >= 1
            for e in game.continuous_effects._rule_effects)
        _check("400.11a/play_from_outside_the_game",
               card.owner == player_idx
               and card in game.players[player_idx].sideboard and named,
               f"{card.name} cast from outside the game by P{player_idx + 1}"
               f" (owner P{card.owner + 1}) without a permission naming it",
               game=game)

    @staticmethod
    def _audit_target_discount(game, player_idx: int, template, targets,
                               printed_generic: int, paid_generic: int):
        """CR 601.2c, 601.2f, restated from raw fields: a spell whose chosen
        target fits its "costs {N} less to cast if it targets <description>"
        hands payment N less generic mana (no less than none); one whose
        targets do not fit pays it all. Restated for descriptions of
        colours, card types and tapped / attacking / blocking state; any
        other is not audited. Observation only."""
        from .rules_audit import enabled as _on, check as _check
        if not _on():
            return
        n, f = template.target_cost_reduction
        keys = {k for k, _ in f.as_tuple()}
        if not keys <= {"zone", "types", "colors", "state", "controller"}:
            return
        fits = False
        for tid in targets or ():
            obj = game.get_card_by_id(tid) if isinstance(tid, int) and tid >= 0 \
                else None
            if obj is None or obj.zone != f.zone:
                continue
            if f.controller == "you" and obj.controller != player_idx:
                continue
            if f.controller == "not_you" and obj.controller == player_idx:
                continue
            types = {t.value for t in obj.template.card_types}
            colours = {c.value for c in obj.template.colors}
            states = {"tapped": bool(obj.tapped),
                      "attacking": bool(getattr(obj, "attacking", False)),
                      "blocking": getattr(obj, "blocking", None) is not None}
            if (not f.types or types & f.types) \
                    and (not f.colors or colours & f.colors) \
                    and (not f.state or any(states.get(st) for st in f.state)):
                fits = True
        want = max(0, printed_generic - n) if fits else printed_generic
        _check("601.2f/target_cost_reduction", paid_generic == want,
               f"{template.name}: targets {'fit' if fits else 'do not fit'} "
               f"its discount; generic {paid_generic} handed to payment, "
               f"{want} due", game=game)

    @staticmethod
    def can_cast(game: "GameState", player_idx: int,
                 card: "CardInstance") -> bool:
        """Check if a player can cast a card."""
        # Late import to avoid a cycle: Phase is defined in game_state.py.
        from .game_state import Phase

        player = game.players[player_idx]
        template = card.template

        # CR 111.2 — a token isn't a card and can never be cast,
        # regardless of what zone a stale instance sits in.
        if getattr(card, 'is_token', False):
            return False

        # Turn-scoped cast-lock ("[target player] can't cast spells
        # this turn" — the silence class).  The effect layer sets
        # `silenced_this_turn` from the oracle clause on resolution;
        # the cast gate enforces it here for the rest of the turn.
        # Applies to every cast route (hand, flashback, escape).
        from . import rules_query
        if rules_query.cast_prohibited(game, player_idx, template):
            return False
        # CR 101.2 / 307.1: a printed timing restriction binds every cast
        # route below, the ones that skip the normal timing check included
        # (madness, warp, escape). Playing a land is not casting.
        if not template.is_land and \
                rules_query.cast_time_restricted(game, player_idx):
            return False
        # CR 601.2f-h: a spell's additional cost is part of its total cost
        # on every cast route below; a mandatory one its caster cannot pay
        # keeps the spell from being cast.
        if not template.is_land and \
                not CastManager.additional_cost_ready(game, player_idx, card):
            return False

        # Madness (CR 702.35b): a card just discarded into exile may be
        # cast from there for its madness cost. The offer is made while
        # the madness trigger resolves, so it ignores sorcery-speed
        # timing (CR 608.2g) — only payability and target legality gate
        # it. `_madness_pending` is raised by that trigger
        # (`DiscardManager.resolve_madness_trigger`) for the duration of
        # the offer only.
        if card.zone == "exile" and getattr(card, '_madness_pending', False):
            if template.madness_cost is None:
                return False
            if (template.is_instant or template.is_sorcery) and \
                    CastManager.targets_allow_cast(game, player_idx,
                                                   card) is None:
                return False
            total_mana = (player.untapped_mana_capacity()
                          + player.mana_pool.total()
                          + player._tron_mana_bonus())
            return (total_mana >= template.madness_cost.cmc
                    and CastManager._can_pay_colored_pips(
                        game, player_idx, player.untapped_mana_sources,
                        template.madness_cost))

        # A permission to play or cast this object from exile (CR 601.2a:
        # "you may play those cards"; a warped card's owner may cast it
        # from exile on a later turn, CR 702.185a): the cast then meets
        # every normal check below -- timing, cost, targets.
        # A card its owner owns outside the game -- its sideboard (CR
        # 400.11a) -- is castable the same way while a permission names it
        # ("you may play a card you own from outside the game this turn").
        exile_permitted = (card.zone in ("exile", "sideboard")
                           and card in getattr(game.players[card.owner],
                                               card.zone)
                           and rules_query.play_permitted(game, player_idx,
                                                          card))
        if card.zone != "hand" and card.zone != "graveyard" \
                and not exile_permitted:
            return False

        # Grafdigger's Cage (and functional reprints): "Players can't
        # cast spells from graveyards or libraries." Oracle-driven gate;
        # applies to flashback/escape and any future graveyard-cast
        # route. Hand-cast is untouched.
        if card.zone in ("graveyard", "library"):
            if game._gy_library_cast_hate_source() is not None:
                return False

        # Graveyard casting: Flashback or Escape
        if card.zone == "graveyard":
            # Escape: can cast from graveyard if we have enough mana AND
            # enough other cards in graveyard to exile
            if template.escape_cost is not None:
                other_gy_cards = sum(1 for c in player.graveyard if c != card)
                if other_gy_cards < template.escape_exile_count:
                    return False  # Not enough cards to exile
                # Check mana for escape cost — quantity then colour (CR 702.19)
                untapped_lands = player.untapped_lands
                total_mana = (player.untapped_mana_capacity() + player.mana_pool.total()
                              + player._tron_mana_bonus())
                if total_mana < template.escape_cost.cmc:
                    return False
                return CastManager._can_pay_colored_pips(
                    game, player_idx, untapped_lands, template.escape_cost)
            elif not card.has_flashback:
                # Harmonize (CR 702.180a): castable for its harmonize cost,
                # whose payability the quantity and colour gates below read
                # (`graveyard_route_cost`); no flashback, no escape, no
                # harmonize -- can't cast from the graveyard.
                if template.harmonize_cost is None:
                    return False
            else:
                # Generic flashback-with-additional-cost parsing.
                # "Flashback—Sacrifice a {subtype}." (Lava Dart pattern)
                # If the printed flashback cost requires sacrificing a
                # land subtype, ensure such a land is available.
                import re as _re_fb
                fb_oracle = (template.oracle_text or '').lower()
                m = _re_fb.search(
                    r'flashback\s*[—\-:]\s*sacrifice a (\w+)', fb_oracle)
                if m:
                    needed = m.group(1).strip()
                    # Match by subtype (Mountain/Island/etc.) or name token
                    matches = [
                        l for l in player.lands
                        if needed in [s.lower() for s in (l.template.subtypes or [])]
                        or needed in (l.template.name or '').lower()
                    ]
                    if not matches:
                        return False  # cannot pay flashback sacrifice cost
        # Cards with no mana cost cannot be cast from hand (CR 202.1a).
        # Covers suspend-only cards (Living End, Ancestral Vision, etc.)
        # that can only be cast via cascade, suspend, or other special
        # means. Detection: has Suspend keyword AND CMC == 0.
        if (card.zone == "hand" and template.cmc == 0
                and Keyword.SUSPEND in template.keywords):
            return False

        if template.is_land:
            max_lands = 1 + player.extra_land_drops
            return player.lands_played_this_turn < max_lands

        is_main_phase = game.current_phase in (Phase.MAIN1, Phase.MAIN2)
        is_active = game.active_player == player_idx

        # A printed "can cast spells only any time they could cast a
        # sorcery" (CR 101.2, 307.1) collapses the instant/flash exemption
        # for the players it covers; the rule effect is derived from the
        # permanent's parsed text (continuous_effects._printed_prohibitions).
        from . import rules_query
        sorcery_locked = rules_query.sorcery_speed_only(game, player_idx)

        # "You may cast <type> spells as though they had flash" (CR 702.8d),
        # granted until the player's next turn (player.flash_permission_types).
        flash_granted = rules_query.cast_as_though_flash(game, player_idx, template)
        if (template.is_instant or template.has_flash or flash_granted) \
                and not sorcery_locked:
            pass
        elif template.is_creature or template.is_sorcery or \
                CardType.ENCHANTMENT in template.card_types or \
                CardType.ARTIFACT in template.card_types or \
                CardType.PLANESWALKER in template.card_types or \
                sorcery_locked:
            if not (is_main_phase and is_active and game.stack.is_empty):
                return False

        # Target validation (CR 601.2c): a spell with a required target
        # cannot be cast if no legal target exists. The unified target
        # solver replaces five scattered ``oracle_l`` substring checks
        # (graveyard-target, "target creature", "target creature you
        # control", _battlefield_legal_targets, evoke-target) with one
        # parser → legality-query pipeline. See
        # docs/proposals/2026-05-02_unified_target_solver.md.
        #
        # The exclude=card argument enforces CR 601.2c — a spell can
        # never target itself in its source zone. Relevant for graveyard-
        # cast spells (Persist) where the card is still in the
        # graveyard list at can_cast time.
        # The requirements a target-conditional discount reads (CR 601.2c).
        discount_requirements = None
        if template.is_instant or template.is_sorcery:
            requirements = CastManager.targets_allow_cast(
                game, player_idx, card,
                CastManager.affordable_x(game, player_idx, template))
            if requirements is None:
                return False
            discount_requirements = requirements

        # Check mana (pool + untapped lands + non-land mana sources + Tron bonus)
        untapped_lands = player.untapped_mana_sources
        total_mana = (player.untapped_mana_capacity() + player.mana_pool.total()
                      + player._tron_mana_bonus())

        # X-cost spells: require minimum mana to cast meaningfully
        if template.x_cost_data:
            x_info = template.x_cost_data
            min_mana = x_info["multiplier"] * max(x_info["min_x"], 1)
            if total_mana < min_mana:
                return False

        # Cost reductions
        # For graveyard casting via native flashback the player pays the printed
        # flashback cost, NOT the regular mana cost (CR 702.33a).  Cards granted
        # flashback by Past in Flames / Snapcaster Mage have flashback_cost=None
        # and continue to pay their regular mana_cost (oracle: "flashback cost is
        # equal to its mana cost").  Lava Dart's flashback cost is sacrifice-only
        # (flashback_cost=None); no mana is needed and the sacrifice is already
        # checked above in the GY-casting block.
        # A graveyard cast's own cost (`graveyard_route_cost`): the mana
        # component of a printed flashback cost -- a cost with no mana
        # component ("Flashback—Sacrifice a Mountain") is an EMPTY ManaCost,
        # not the printed mana cost; cards granted flashback by another
        # effect (Past in Flames) are not on this path and pay their printed
        # cost, as their oracle says -- or a harmonize cost after the best
        # reduction a tapped creature gives (CR 702.180b).
        _route_cost = CastManager.graveyard_route_cost(game, player_idx, card)
        _using_flashback_cost = _route_cost is not None
        _flashback_mana = _route_cost if _route_cost is not None \
            else CastManager._flashback_mana_cost(template)
        # Quantity arithmetic starts from the LEAST mana that pays the
        # cost (`min_mana`): identical to `cmc` except that a two-brid pip
        # {2/W} counts 1 (a Plains pays it), not its mana value 2.
        effective_cmc = (_flashback_mana.min_mana
                         if _using_flashback_cost
                         else template.mana_cost.min_mana)
        # Domain cost reduction (oracle-derived template property)
        if template.domain_reduction > 0:
            domain = game._count_domain(player_idx)
            effective_cmc = max(
                0, effective_cmc - template.domain_reduction * domain)
        # Generic cost reduction from permanents on battlefield
        from .oracle_resolver import count_cost_reducers, self_cost_reduction
        generic_reduction = rules_query.cost_delta(game, player_idx, template)
        if generic_reduction > 0:
            effective_cmc = max(0, effective_cmc - generic_reduction)
        # Self-scaling reduction ("this spell costs {N} less for each
        # <live unit>") — generic-only, already capped by the helper.
        own_reduction = self_cost_reduction(game, player_idx, template)
        if own_reduction > 0:
            effective_cmc = max(0, effective_cmc - own_reduction)
        # A discount for a target the spell may choose (CR 601.2c, 601.2f):
        # castable when the discounted cost is payable with a fitting
        # legal target to choose.
        if template.target_cost_reduction and discount_requirements:
            from .oracle_resolver import best_target_cost_reduction
            effective_cmc = max(0, effective_cmc - best_target_cost_reduction(
                game, player_idx, template, discount_requirements,
                source=card))
        # Affinity for artifacts
        if Keyword.AFFINITY in template.keywords:
            artifact_count = sum(
                1 for c in player.battlefield
                if CardType.ARTIFACT in c.template.card_types
            )
            effective_cmc = max(0, effective_cmc - artifact_count)
        # Delve
        if template.has_delve:
            gy_count = len(player.graveyard)
            colored_cost = template.mana_cost.non_generic_pips
            generic_portion = max(0, effective_cmc - colored_cost)
            delve_reduction = min(gy_count, generic_portion)
            effective_cmc = max(colored_cost, effective_cmc - delve_reduction)

        # CR 601.2f — every reduction above (domain, "cost {N} less"
        # permanents, self-scaling, affinity, delve) reaches the GENERIC
        # component only.  Whatever they subtracted, the coloured,
        # colourless and hybrid pips remain owed: floor the quantity here
        # so no stack of reducers can quote a spell with pips as free.
        # (Hybrid pips folded into `generic` upstream used to slip under
        # this — the 2026-09-07 Manamorphose-for-nothing exploit.)
        _pip_cost = (_flashback_mana if _using_flashback_cost
                     else template.mana_cost)
        effective_cmc = max(effective_cmc, _pip_cost.non_generic_pips)

        # Phyrexian mana (CR 107.4f): each {C/P} pip in the cost may be paid
        # with 2 life INSTEAD of one mana of that pip's colour.  Waiving a pip
        # therefore does TWO things — it drops one mana off the quantity AND
        # removes one COLOURED requirement — and the second half is what makes
        # Dismember castable off Mountains.  The quantity half is applied
        # optimistically here (largest waiver life can afford) so the early
        # quantity gates below cannot reject a spell life could pay for; the
        # exact per-colour waiver is chosen by the colour solver further down,
        # which is the only place that can tell whether waiving a given pip is
        # legal.  `effective_cmc` itself is left un-discounted so the improvise
        # and delve arithmetic above/below keeps its printed floor.
        phyrexian_pips = ({} if _using_flashback_cost
                          else dict(template.mana_cost.phyrexian))
        max_phyrexian_waived = min(
            sum(phyrexian_pips.values()),
            CastManager._phyrexian_pips_life_can_pay(player.life))

        # Evoke (CR 702.74a): "You may cast this spell by paying [cost]
        # rather than paying its mana cost" -- a choice the caster may make
        # whenever the printed evoke cost can be paid, not a fallback for
        # short mana (Bug E3: five Mountains and a white card in hand once
        # left Solitude uncastable). The creature's targets, if any, are
        # its enter trigger's, chosen as the trigger is put on the stack
        # (CR 603.3d), not the spell's; whether to evoke is the
        # controller's call (`should_evoke`).
        if (template.evoke_cost is not None
                and CastManager.evoke_payable(game, player_idx, card)
                and game.callbacks.should_evoke(game, player_idx, card)):
            return True  # castable for its evoke cost

        # Spectacle alternative cost (CR 702.131): may cast for spectacle cost
        # if an opponent lost life this turn — quantity then colour check.
        if template.spectacle_cost is not None:
            opp_lost_life = any(
                game.players[i].life_lost_this_turn > 0
                for i in range(len(game.players))
                if i != player_idx
            )
            if (opp_lost_life
                    and total_mana >= template.spectacle_cost.cmc
                    and CastManager._can_pay_colored_pips(
                        game, player_idx, untapped_lands, template.spectacle_cost)):
                return True

        # Dash alternative cost — verify quantity then colour (CR 702.32)
        if template.dash_cost is not None:
            if (total_mana >= template.dash_cost.cmc
                    and CastManager._can_pay_colored_pips(
                        game, player_idx, untapped_lands, template.dash_cost)):
                return True

        # Warp alternative cost — check payability against parsed warp_cost,
        # not just "total_mana >= 1" (the old check caused infinite loops when
        # the warp cost could be quoted as castable but the normal-cost payment
        # path failed for color reasons inside cast_spell).
        # CR 702.185a: the warp cost is paid instead of the mana cost, for
        # a cast from the hand; nothing else gates it.
        oracle = (template.oracle_text or "").lower()
        if template.warp_cost is not None and card.zone == "hand":
            if (total_mana >= template.warp_cost.cmc
                    and CastManager._can_pay_colored_pips(
                        game, player_idx, player.untapped_lands,
                        template.warp_cost)):
                return True

        # Improvise: tap artifacts to pay generic. Keyword.IMPROVISE is
        # populated at DB load via KEYWORD_MAP — no runtime oracle
        # inspection.  Improvise pays GENERIC only, so the colored portion
        # of the cost is a floor the artifact taps cannot reduce.
        if Keyword.IMPROVISE in template.keywords:
            # An artifact that taps for mana is already in `total_mana`:
            # tapped either way, it pays one mana, never two (CR 702.126a,
            # 605.1a).
            sources = {c.instance_id for c in player.untapped_mana_sources}
            untapped_artifacts = sum(
                1 for c in player.battlefield
                if CardType.ARTIFACT in c.template.card_types
                and not c.template.is_land
                and not getattr(c, 'tapped', False)
                and c is not card
                and c.instance_id not in sources
            )
            colored_floor = template.mana_cost.non_generic_pips
            improvise_cmc = max(colored_floor,
                                effective_cmc - untapped_artifacts)
            if total_mana >= improvise_cmc:
                effective_cmc = improvise_cmc
                # Improvise reduces generic only (CR 702.125a); coloured pips
                # still require real coloured sources — fall through to MRV.

        # An alternative cost that exiles a card from hand (CR 118.9):
        # castable whenever a card of its colour is in hand under the
        # cost's printed condition; whether to pay it that way is the
        # controller's choice at cast time (`cast_spell`).
        if CastManager.alternative_exile_candidates(game, player_idx, card):
            return True

        # Quantity floor: the cheapest the cost can get is the printed
        # cost minus every Phyrexian pip life can cover (computed here, after
        # improvise has had its say on `effective_cmc`).
        min_effective_cmc = max(0, effective_cmc - max_phyrexian_waived)
        if total_mana < min_effective_cmc:
            return False

        # Detailed color check using greedy constraint solving (MRV).
        # Use flashback cost when casting a native-flashback card from GY.
        cost = (_flashback_mana
                if _using_flashback_cost
                else template.mana_cost)
        color_needs = CastManager._color_pip_list(cost)

        # Routes through `_effective_produces_mana` so Leyline of the
        # Guildpact and dynamic mana abilities (E1: Mox Opal metalcraft,
        # CR 702.98) contribute the right colour set for the feasibility
        # solver.
        # E1: one source per mana UNIT — a multi-mana land contributes
        # one entry per unit (fixed karoo units stay single-color).
        sources = CastManager._mana_source_units(game, player_idx,
                                                 untapped_lands)

        if len(sources) < min_effective_cmc:
            return False

        # CR 107.4f — try every Phyrexian waiver life can afford, fewest pips
        # first, and accept the spell if ANY of them is payable.  A waived pip
        # drops out of `color_needs` (it is no longer a coloured requirement)
        # and off the quantity, so exactly one pass of the existing MRV solver
        # decides each candidate.  With no Phyrexian pips this degenerates to
        # a single pass over the printed cost — unchanged behaviour for the
        # other ~22k cards.
        for waived in CastManager._phyrexian_waivers(phyrexian_pips,
                                                     max_phyrexian_waived):
            k = sum(waived.values())
            if CastManager._color_assignment_feasible(
                    sources,
                    CastManager._without_waived_pips(color_needs, waived),
                    max(0, effective_cmc - k)):
                break
        else:
            return False

        # Blink spells require a friendly creature target
        if 'blink' in (template.tags or set()):
            if not player.creatures:
                return False

        return True

    # ─── Phyrexian mana (CR 107.4f) ───────────────────────────────────
    #
    # "{C/P} can be paid with either {C} or 2 life."  Two consequences the
    # cast path must respect, and one invariant:
    #   * a waived pip is no longer a COLOURED requirement — Dismember
    #     ({1}{B/P}{B/P}) is castable with no black source at all, which is
    #     the entire reason decks play it;
    #   * only that pip's OWN colour is waived — {U}{G/P} still demands a
    #     blue source, so a blanket "ignore the coloured pips" rule is wrong
    #     in the other direction;
    #   * legality (`can_cast`) and payment (`cast_spell`) call the SAME
    #     helpers with the SAME life rule, so `can_cast` can never green-light
    #     a waiver the payment then refuses.
    #
    # Life rule: `life > 2 * waived` (strict).  Paying down to exactly 0 is
    # lethal (CR 104.3b), so a player may never spend their last 2 life on a
    # Phyrexian pip; the payment path has always used the strict form and the
    # legality path now matches it exactly.

    @staticmethod
    def _phyrexian_pips_life_can_pay(life: int) -> int:
        """Largest pip count N satisfying `life > 2 * N` (CR 107.4f)."""
        return max(0, (life - 1) // 2)

    @staticmethod
    def _phyrexian_waivers(pips: dict, max_waived: int):
        """Yield each waiver {colour: pips paid with life}, fewest pips first.

        `pips` is a colour -> count map (``ManaCost.phyrexian``).  Always
        yields the empty waiver first, so a cost that is payable with real
        mana never spends life.
        """
        colors = sorted(pips)
        options = []
        for counts in _product(*[range(pips[c] + 1) for c in colors]):
            total = sum(counts)
            if total <= max_waived:
                options.append(
                    (total, {c: n for c, n in zip(colors, counts) if n}))
        options.sort(key=lambda item: item[0])
        for _total, waived in options:
            yield waived

    @staticmethod
    def _choose_phyrexian_waiver(game: "GameState", player_idx: int,
                                 cost: "ManaCost") -> dict:
        """Pick the FEWEST Phyrexian pips to pay with life (CR 107.4f).

        A deck that actually has the colour should not bleed life for
        nothing, so the empty waiver is tried first and only grows until the
        remainder is payable.  Uses the same feasibility solver as
        ``can_cast``, so a spell legality approved is a spell payment can
        settle.  Falls back to the cheapest COLOUR-feasible waiver when no
        candidate clears the quantity bar with the raw printed cost: the
        payment funnel applies cost reductions this side cannot see, and
        those reduce generic only — never a coloured pip.
        """
        player = game.players[player_idx]
        pips = dict(cost.phyrexian)
        if not pips:
            return {}
        sources = CastManager._mana_source_units(
            game, player_idx, player.untapped_mana_sources)
        color_needs = CastManager._color_pip_list(cost)
        max_waived = min(sum(pips.values()),
                         CastManager._phyrexian_pips_life_can_pay(player.life))
        color_only_fallback = None
        for waived in CastManager._phyrexian_waivers(pips, max_waived):
            k = sum(waived.values())
            needs = CastManager._without_waived_pips(color_needs, waived)
            if CastManager._color_assignment_feasible(sources, needs,
                                                      max(0, cost.min_mana - k)):
                return waived
            if (color_only_fallback is None
                    and CastManager._color_assignment_feasible(
                        sources, needs, len(needs))):
                color_only_fallback = waived
        return color_only_fallback if color_only_fallback is not None else {}

    @staticmethod
    def _cost_without_pips(cost: "ManaCost", waived: dict) -> "ManaCost":
        """The mana still owed once `waived` Phyrexian pips are paid in life.

        Only the waived pips' own colours shrink; every other coloured pip
        and the generic portion survive untouched.
        """
        if not waived:
            return cost
        from .mana import ManaCost
        field_of = {"W": "white", "U": "blue", "B": "black",
                    "R": "red", "G": "green", "C": "colorless"}
        amounts = {"generic": cost.generic, "white": cost.white,
                   "blue": cost.blue, "black": cost.black, "red": cost.red,
                   "green": cost.green, "colorless": cost.colorless}
        left = dict(cost.phyrexian)
        for color, count in waived.items():
            key = field_of[color]
            amounts[key] = max(0, amounts[key] - count)
            left[color] = max(0, left.get(color, 0) - count)
        residual = ManaCost(**amounts)
        residual.phyrexian = {c: n for c, n in left.items() if n}
        residual.hybrid = list(cost.hybrid)
        return residual

    @staticmethod
    def _color_pip_list(cost: "ManaCost") -> list:
        """Flatten a cost's non-generic pips into one OPTION TUPLE per pip.

        A fixed colour pip is ("R",); a hybrid pip (CR 107.4e) is its
        colours, ("R", "G"); a two-brid pip {2/W} is ("W", "2") — the
        digit option meaning "that much generic instead".  The MRV
        solver treats all three uniformly.
        """
        needs = []
        for color, needed in [("W", cost.white), ("U", cost.blue),
                              ("B", cost.black), ("R", cost.red),
                              ("G", cost.green), ("C", cost.colorless)]:
            needs.extend([(color,)] * needed)
        needs.extend(tuple(p) for p in cost.hybrid)
        return needs

    @staticmethod
    def _without_waived_pips(color_needs: list, waived: dict) -> list:
        """Drop the waived Phyrexian pips from a flattened pip list."""
        if not waived:
            return color_needs
        remaining = list(color_needs)
        for color, count in waived.items():
            for _ in range(count):
                remaining.remove((color,))
        return remaining

    @staticmethod
    def _mana_source_units(game: "GameState", player_idx: int,
                           untapped_lands) -> list:
        """One colour-option set per UNIT of mana currently available."""
        from .mana_payment import ManaPayment as _MP
        player = game.players[player_idx]
        sources = []
        for land in untapped_lands:
            for options in _MP.land_mana_units(game, player_idx, land):
                sources.append(set(options))
        for color in ["W", "U", "B", "R", "G", "C"]:
            for _ in range(player.mana_pool.get(color)):
                sources.append({color})
        # A source the payment path may sacrifice for mana (CR 605.3a): its
        # units pay a coloured pip as any unit does.
        for _perm, units in _MP.sacrifice_mana_sources(game, player_idx):
            for options in units:
                sources.append(set(options))
        # CR 726.4 loop shortcut: an unbounded mana engine (free
        # self-untapping mana source — `ActivationManager.
        # unbounded_mana_engines`) yields its printed units once per
        # iteration; the same finite allowance the capacity estimate and
        # the payment path use, so feasibility, estimate and payment agree
        # on both QUANTITY and COLOUR.
        from .activation import ActivationManager
        from .constants import LOOP_SHORTCUT_MANA
        for engine in ActivationManager.unbounded_mana_engines(game, player_idx):
            units = _MP.land_mana_units(game, player_idx, engine)
            for _ in range(LOOP_SHORTCUT_MANA):
                for options in units:
                    sources.append(set(options))
        return sources

    @staticmethod
    def _color_assignment_feasible(sources: list, color_needs: list,
                                   total_needed: int) -> bool:
        """MRV greedy: can each non-generic pip claim its own source, with
        enough sources left over for the generic remainder?

        `color_needs` holds option tuples (see `_color_pip_list`): a pip
        is satisfied by a source producing ANY of its colour options.  A
        two-brid pip that no source can colour falls back to its digit
        alternative, which joins the generic remainder.
        """
        used = [False] * len(sources)
        remaining_needs = list(color_needs)
        # `total_needed` is in MINIMUM-payment units (`ManaCost.min_mana`):
        # every pip counts 1.  A pip paid with a colour covers its 1; a
        # two-brid pip paid with its digit instead needs `digit` sources,
        # i.e. `digit - 1` more than the 1 already inside `total_needed`.
        paid_pips = 0
        extra_generic = 0

        def _matches(pip, source):
            return any(o in source for o in pip)

        while remaining_needs:
            # Re-sort by scarcity
            remaining_needs.sort(
                key=lambda p: sum(
                    1 for i, s in enumerate(sources)
                    if _matches(p, s) and not used[i])
            )
            pip = remaining_needs.pop(0)
            # Find least-flexible unused source
            best_idx = -1
            best_flex = 999
            for i, s in enumerate(sources):
                if not used[i] and _matches(pip, s):
                    flex = len(s)
                    if flex < best_flex:
                        best_flex = flex
                        best_idx = i
            if best_idx == -1:
                digits = [o for o in pip if o.isdigit()]
                if not digits:
                    return False
                extra_generic += int(digits[0]) - 1
                continue
            used[best_idx] = True
            paid_pips += 1

        # Check total mana (generic portion): whatever the colour
        # assignments did not cover must come from spare sources.
        remaining_sources = sum(1 for u in used if not u)
        return remaining_sources >= total_needed + extra_generic - paid_pips

    # ─── Shared colour-verification helper ────────────────────────────

    @staticmethod
    def _pays_printed_flashback_cost(card: "CardInstance") -> bool:
        """CR 702.33a: a card cast from the graveyard with its OWN printed
        flashback pays the flashback cost rather than its mana cost.  A
        card granted flashback by another effect (Past in Flames: "its
        flashback cost is equal to its mana cost") is not on this path —
        `has_flashback` is set for both, the printed keyword only for the
        former (`printed_flashback`, the card's typed cost).
        """
        template = card.template
        return (card.zone == "graveyard"
                and bool(getattr(card, 'has_flashback', False))
                and printed_flashback(template))

    @staticmethod
    def harmonize_route(card: "CardInstance") -> bool:
        """CR 702.180a: a card in a graveyard with a harmonize cost and no
        flashback or escape of its own to be cast with instead."""
        template = card.template
        return (card.zone == "graveyard"
                and template.harmonize_cost is not None
                and not getattr(card, 'has_flashback', False)
                and template.escape_cost is None)

    @staticmethod
    def harmonize_tappers(game: "GameState", player_idx: int) -> list:
        """The untapped creatures a harmonize caster may tap to reduce the
        cost (CR 702.180b)."""
        return [c for c in game.players[player_idx].creatures if not c.tapped]

    @staticmethod
    def reduced_generic(cost: "ManaCost", amount: int) -> "ManaCost":
        """`cost` with its generic part reduced by up to `amount` (CR
        601.2f: a generic reduction never touches a coloured pip)."""
        import dataclasses
        return dataclasses.replace(cost, generic=max(0, cost.generic - amount),
                                   hybrid=list(cost.hybrid),
                                   phyrexian=dict(cost.phyrexian))

    @staticmethod
    def graveyard_route_cost(game: "GameState", player_idx: int,
                             card: "CardInstance") -> "ManaCost | None":
        """The cost a graveyard cast pays instead of the mana cost: a
        printed flashback cost's mana (CR 702.33a), or the harmonize cost
        reduced by the greatest power among the creatures its caster could
        tap (CR 702.180a/b); None for any other cast."""
        if CastManager._pays_printed_flashback_cost(card):
            return CastManager._flashback_mana_cost(card.template)
        if CastManager.harmonize_route(card):
            power = max((c.power or 0 for c in
                         CastManager.harmonize_tappers(game, player_idx)),
                        default=0)
            return CastManager.reduced_generic(card.template.harmonize_cost,
                                               power)
        return None

    @staticmethod
    def _flashback_mana_cost(template) -> "ManaCost":
        """The mana component of a printed flashback cost.  None in the
        parsed field means "no mana to pay" (a sacrifice-only cost such as
        "Flashback—Sacrifice a Mountain"), which is an EMPTY cost — not the
        printed mana cost.  The payment path used to fall back to the
        printed cost here and tapped a land as well as sacrificing one
        (2026-09-08)."""
        from .mana import ManaCost
        return template.flashback_cost if template.flashback_cost is not None else ManaCost()

    @staticmethod
    def _add_kicker(base: "ManaCost", kicker: "ManaCost", times: int) -> "ManaCost":
        """base + `times` × kicker, per-pip (CR 702.33: kicker is an
        ADDITIONAL cost). Colour, colourless and generic pips add; hybrid
        pip lists concatenate. No card names — mana arithmetic only."""
        from .mana import ManaCost
        return ManaCost(
            white=base.white + times * kicker.white,
            blue=base.blue + times * kicker.blue,
            black=base.black + times * kicker.black,
            red=base.red + times * kicker.red,
            green=base.green + times * kicker.green,
            colorless=base.colorless + times * kicker.colorless,
            generic=base.generic + times * kicker.generic,
            hybrid=list(base.hybrid) + list(kicker.hybrid) * times,
        )

    @staticmethod
    def lock_that_counters(game: "GameState", player_idx: int, template,
                           mana_spent: "Optional[int]" = None,
                           colors_spent=None,
                           pays_x: bool = True) -> "Optional[CardInstance]":
        """The permanent whose cast-triggered counter counters a cast of
        `template` by `player_idx` now, or None: `cast_counters`, the
        predicate `cast_spell` counters by, read before the cast.

        `mana_spent` and `colors_spent` are what the cast's route spends on
        its cost apart from X (CR 601.2f-h), and `pays_x` whether that route
        pays the mana cost, whose X it then chooses (a cast without paying
        it has X = 0, CR 107.3b). The route is its caster's choice, so the
        AI supplies them (`ai.effective_cmc.counter_on_cast`). Left as they
        default, the cast is an ordinary one, spending its mana value,
        coloured mana exactly when it has a coloured pip. A counter on the
        battlefield is a certainty, not a hidden-hand belief: before the AI
        read it, it fed card after card into a visible Chalice (2026-09-08).
        """
        from . import rules_query
        if not rules_query.spell_can_be_countered(game, player_idx, template):
            return None                 # CR 101.2: it can't be countered
        # An X spell's mana value on the stack is chosen with its X as it
        # is cast (CR 202.3e, 601.2b): read here at the largest X its caster
        # can pay once the rest of the cost is paid.
        cost = template.mana_cost
        if colors_spent is None:
            colors_spent = {"W", "U", "B", "R", "G"} if cost is not None and (
                cost.white or cost.blue or cost.black or cost.red
                or cost.green or cost.hybrid) else set()
        x_pips = getattr(cost, "x_count", 0) if cost is not None else 0
        mana_value = template.cmc or 0
        fixed = mana_value if mana_spent is None else mana_spent
        x_mana = 0
        if x_pips and pays_x:
            player = game.players[player_idx]
            available = (player.untapped_mana_capacity()
                         + player.mana_pool.total())
            x_mana = x_pips * max(0, (available - fixed) // x_pips)
        locks = CastManager.cast_counters(
            game, player_idx, template, mana_value + x_mana, fixed + x_mana,
            colors_spent)
        return locks[0] if locks else None

    @staticmethod
    def cast_counters(game: "GameState", caster_idx: int, template,
                      mana_value: int, mana_spent: int,
                      colors_spent) -> "List[CardInstance]":
        """Every battlefield permanent whose cast-triggered counter names
        this cast (CR 603.2, 701.6), from its typed `cast_counter`: cast by
        a player it covers ("a player" -- its controller included -- or "an
        opponent"), a spell of the kind it names at the spell's mana value
        on the stack (CR 202.3e), under its condition (no mana / no coloured
        mana spent), and -- for "triggers only once each turn" -- not yet
        triggered this turn. The one predicate the cast and the AI read."""
        from .cards import CardType
        out = []
        spent_colour = bool(set(colors_spent or ()) & {"W", "U", "B", "R", "G"})
        fired = getattr(game, "_cast_counters_fired", set())
        types = set(template.card_types)
        for p in game.players:
            for perm in p.battlefield:
                cc = getattr(perm.template, "cast_counter", None)
                if cc is None:
                    continue
                who, kind, condition, once = cc
                if who == "opponent" and perm.controller == caster_idx:
                    continue
                if kind == "noncreature" and CardType.CREATURE in types:
                    continue
                if kind == "artifact_instant_sorcery" and not types & {
                        CardType.ARTIFACT, CardType.INSTANT, CardType.SORCERY}:
                    continue
                if kind == "mana_value_equals_charge" and \
                        perm.other_counters.get("charge", 0) != mana_value:
                    continue
                if condition == "no_mana_spent" and mana_spent > 0:
                    continue
                if condition == "no_colored_mana_spent" and spent_colour:
                    continue
                if once and (perm.instance_id, game.turn_number) in fired:
                    continue
                out.append(perm)
        return out

    @staticmethod
    def _spend_once_each_turn(game: "GameState", locks) -> None:
        """A "triggers only once each turn" counter that triggered on this
        cast has triggered for the turn, whichever counter countered."""
        for perm in locks:
            if perm.template.cast_counter[3]:
                if not hasattr(game, "_cast_counters_fired"):
                    game._cast_counters_fired = set()
                game._cast_counters_fired.add((perm.instance_id,
                                               game.turn_number))

    @staticmethod
    def evoke_exile_candidates(player, card) -> list:
        """The cards an evoke cost that exiles "a <colour> card from your
        hand" may take (CR 702.74a): every other card in the hand whose
        colour is that colour (CR 105.2), a land of the colour included.
        Empty for a mana evoke cost, which exiles nothing."""
        color = card.template.evoke_exile_color
        if color is None:
            return []
        return [c for c in player.hand
                if c is not card and color in c.colors]

    @staticmethod
    def _choose_exile_from_hand(game: "GameState", player_idx: int, spell,
                                candidates: list):
        """The card a cost exiles from the caster's hand (CR 601.2h): the
        controller's pick among `candidates` (`choose_exile_from_hand`;
        the first candidate when the callbacks offer no such choice).
        None when there is none, the controller declines, or the pick is
        not one the cost may take."""
        if not candidates:
            return None
        ask = getattr(game.callbacks, "choose_exile_from_hand", None)
        pick = (ask(game, player_idx, spell, list(candidates))
                if ask is not None else candidates[0])
        return pick if any(pick is c for c in candidates) else None

    @staticmethod
    def evoke_payable(game: "GameState", player_idx: int, card) -> bool:
        """The printed evoke cost can be paid now (CR 601.2f-h): its mana,
        quantity then colour, and for an exile cost a card of its colour
        to exile. Timing, and the choice to evoke, are the cast's."""
        t = card.template
        cost = t.evoke_cost
        if cost is None:
            return False
        player = game.players[player_idx]
        if (t.evoke_exile_color is not None
                and not CastManager.evoke_exile_candidates(player, card)):
            return False
        return cost.cmc == 0 or CastManager.mana_payable(game, player_idx,
                                                         cost)

    @staticmethod
    def mana_payable(game: "GameState", player_idx: int, cost,
                     exclude_instance_id: "Optional[int]" = None) -> bool:
        """`cost` can be paid from the player's mana now: quantity, then
        colour -- the check an alternative cost's mana reads.
        `exclude_instance_id` keeps a permanent out of the payment, as the
        payer's own parameter does (a source paying for its own ability,
        or a land animated by the payment it does not join)."""
        player = game.players[player_idx]
        total = (player.untapped_mana_capacity() + player.mana_pool.total()
                 + player._tron_mana_bonus())
        sources = player.untapped_mana_sources
        if exclude_instance_id is not None:
            held = [s for s in sources if s.instance_id == exclude_instance_id]
            if held:
                from .mana_payment import ManaPayment
                total -= len(ManaPayment.land_mana_units(game, player_idx,
                                                         held[0]))
                sources = [s for s in sources
                           if s.instance_id != exclude_instance_id]
        return (total >= cost.cmc and CastManager._can_pay_colored_pips(
            game, player_idx, sources, cost))

    @staticmethod
    def alternative_exile_candidates(game: "GameState", player_idx: int,
                                     card) -> list:
        """The cards the alternative cost "exile a <colour> card from your
        hand rather than pay this spell's mana cost" may take now (CR
        118.9): every other card in the hand whose colour is that colour
        (CR 105.2), while the cost's printed condition holds ("if it's not
        your turn"). Empty when the spell prints no such cost."""
        t = card.template
        color = t.alternate_exile_color
        if color is None:
            return []
        if t.alternate_exile_not_your_turn and game.active_player == player_idx:
            return []
        return [c for c in game.players[player_idx].hand
                if c is not card and color in c.colors]

    @staticmethod
    def _audit_x_paid(game: "GameState", card, x_value: int,
                      unpaid: int) -> None:
        """CR 601.2f-h, restated from the X payment's own tally: the X a
        spell is cast with is paid in full -- no part of it is paid by no
        mana. Observation only."""
        from . import rules_audit
        if rules_audit.enabled():
            rules_audit.check(
                "601.2h/x_cost_paid", unpaid <= 0,
                f"{card.name} cast with X={x_value}, {unpaid} of it unpaid",
                game=game)

    @staticmethod
    def _can_pay_colored_pips(game: "GameState", player_idx: int,
                              untapped_lands, cost: "ManaCost") -> bool:
        """Return True iff lands + mana pool can satisfy cost's coloured pips.

        Used by alternative-cost mechanics (dash, escape, warp, spectacle)
        that replace the normal mana cost with a different ManaCost object.
        Applies the same MRV (minimum-remaining-values) greedy algorithm as
        the main can_cast colour check.  Does NOT verify total quantity —
        callers confirm ``total_mana >= cost.cmc`` first.

        Phyrexian pips (CR 107.4f) on the alternative cost are waived by the
        same rule the main path and the payment path use: because the pips
        live on ``ManaCost`` rather than on the card, every alternative cost
        parsed by ``parse_mana_cost_mtgjson`` gets this for free.
        """
        player = game.players[player_idx]
        sources = CastManager._mana_source_units(game, player_idx,
                                                 untapped_lands)
        color_needs = CastManager._color_pip_list(cost)

        if not color_needs:
            return True  # No coloured pips — quantity check already done

        pips = dict(cost.phyrexian)
        max_waived = min(sum(pips.values()),
                         CastManager._phyrexian_pips_life_can_pay(player.life))
        for waived in CastManager._phyrexian_waivers(pips, max_waived):
            needs = CastManager._without_waived_pips(color_needs, waived)
            # Quantity is the caller's job; ask only the colour question.
            if CastManager._color_assignment_feasible(sources, needs,
                                                      len(needs)):
                return True
        return False

    # ─── Suspend (LE-E2) ─────────────────────────────────────────────
    # Parse "Suspend N—{cost}" from oracle text. Returns (N, ManaCost) or
    # None if the card has no suspend clause. Kept local to the cast path
    # because no other subsystem needs these primitives.
    @staticmethod
    def _parse_suspend_clause(template) -> "tuple | None":
        """Parse 'Suspend N—{cost}' from oracle text.

        Returns (counter_count, ManaCost) on match, else None. Uses the
        oracle text as the single source of truth; no card-name tables.
        """
        import re as _re_s
        from .mana import ManaCost
        oracle = (template.oracle_text or "")
        # Accept em-dash, en-dash, or hyphen after the N.
        m = _re_s.search(r"Suspend\s+(\d+)\s*[—\-–]\s*([^\n(.,]+)", oracle)
        if not m:
            return None
        n = int(m.group(1))
        cost_str = m.group(2).strip()
        # Parse the mana portion using the existing MTGJSON parser.
        from .card_database import parse_mana_cost_mtgjson
        try:
            cost = parse_mana_cost_mtgjson(cost_str)
        except Exception:
            return None
        return n, cost

    @staticmethod
    def can_suspend(game: "GameState", player_idx: int,
                    card: "CardInstance") -> bool:
        """Legality check for paying a card's suspend cost from hand.

        Requirements: card is in hand, has SUSPEND keyword, has a parseable
        Suspend clause, and the controller can pay the suspend mana cost
        from untapped lands + mana pool.
        """
        if card.zone != "hand":
            return False
        template = card.template
        if Keyword.SUSPEND not in template.keywords:
            return False
        parsed = CastManager._parse_suspend_clause(template)
        if parsed is None:
            # The card carries the SUSPEND keyword (it HAS the alternative-cast
            # mechanic) but the engine's alt-cast enumeration cannot parse its
            # Suspend clause — a suspend-only card left in this state is
            # silently uncastable. Record the miss (parallel to the spell/etb/
            # activated sinks) so a new card whose clause we can't read turns
            # the guardrail red instead of sitting dead in hand.
            from .effect_diagnostics import record_unhandled_effect
            record_unhandled_effect(template.name, "alt_cast")
            return False
        _, cost = parsed

        player = game.players[player_idx]
        untapped_lands = player.untapped_lands
        total_mana = (player.untapped_mana_capacity() + player.mana_pool.total()
                      + player._tron_mana_bonus())
        if total_mana < cost.cmc:
            return False

        # Colored-mana feasibility via the same MRV solver the normal
        # cast path uses. Keeps the suspend gate honest for cards like
        # Ancestral Vision ({U}).
        color_needs = []
        for color, needed in [("W", cost.white), ("U", cost.blue),
                              ("B", cost.black), ("R", cost.red),
                              ("G", cost.green), ("C", cost.colorless)]:
            for _ in range(needed):
                color_needs.append(color)

        # E1: one source per mana UNIT — a multi-mana land contributes
        # one entry per unit (fixed karoo units stay single-color).
        from .mana_payment import ManaPayment as _MP
        sources = []
        for land in untapped_lands:
            for options in _MP.land_mana_units(game, player_idx, land):
                sources.append(set(options))
        for color in ["W", "U", "B", "R", "G", "C"]:
            pool_amount = player.mana_pool.get(color)
            for _ in range(pool_amount):
                sources.append({color})

        if len(sources) < cost.cmc:
            return False

        used = [False] * len(sources)
        remaining_needs = list(color_needs)
        while remaining_needs:
            remaining_needs.sort(
                key=lambda c: sum(
                    1 for i, s in enumerate(sources)
                    if c in s and not used[i])
            )
            c = remaining_needs.pop(0)
            best_idx = -1
            best_flex = 999
            for i, s in enumerate(sources):
                if not used[i] and c in s:
                    flex = len(s)
                    if flex < best_flex:
                        best_flex = flex
                        best_idx = i
            if best_idx == -1:
                return False
            used[best_idx] = True

        remaining_sources = sum(1 for u in used if not u)
        generic_needed = cost.cmc - len(color_needs)
        return remaining_sources >= generic_needed

    @staticmethod
    def suspend_card(game: "GameState", player_idx: int,
                     card: "CardInstance") -> bool:
        """Pay the suspend cost, exile the card with time counters.

        Returns True on success. On failure (costs un-payable, bad state,
        no suspend clause) returns False without mutating state.
        """
        if not CastManager.can_suspend(game, player_idx, card):
            return False
        parsed = CastManager._parse_suspend_clause(card.template)
        n, cost = parsed  # parsed is guaranteed non-None by can_suspend

        player = game.players[player_idx]
        # Pay the suspend mana cost by tapping lands / draining pool.
        if not game.tap_lands_for_mana(player_idx, cost,
                                        card_name=card.template.name):
            return False

        # Move from hand to exile; mark as suspended with N counters.
        if card in player.hand:
            player.hand.remove(card)
        card.zone = "exile"
        card.suspended = True
        card.suspend_counters = n
        player.exile.append(card)
        game.log.append(
            f"T{game.display_turn} P{player_idx+1}: Suspend {card.template.name} "
            f"({n} time counter{'s' if n != 1 else ''})")
        return True

    # ── Plot (CR 702.170) — a deferred-cast-from-exile mechanic in the
    #    warp/suspend family. Pay the plot cost and exile the card from hand;
    #    cast it for FREE as a sorcery on a LATER turn. Generic (typed-field
    #    driven, no card names); reuses the proven suspend/rebound free-cast
    #    path (cast_spell(free_cast=True)) so ETB/storm/cascade wiring applies.
    @staticmethod
    def can_plot(game: "GameState", player_idx: int,
                 card: "CardInstance") -> bool:
        """Legality of paying a card's plot cost from hand. Sorcery-speed /
        phase gating is applied by the caller (get_legal_plays / the AI's
        special-action enumeration), mirroring suspend."""
        template = card.template
        if getattr(template, 'plot_cost', None) is None:
            return False
        player = game.players[player_idx]
        if card not in player.hand:
            return False
        total_mana = (player.untapped_mana_capacity()
                      + player.mana_pool.total()
                      + player._tron_mana_bonus())
        return (total_mana >= template.plot_cost.cmc
                and CastManager._can_pay_colored_pips(
                    game, player_idx, player.untapped_lands, template.plot_cost))

    @staticmethod
    def plot_card(game: "GameState", player_idx: int,
                  card: "CardInstance") -> bool:
        """Pay the plot cost and exile the card from hand (CR 702.170).
        Returns True on success; on failure returns False without mutating."""
        if not CastManager.can_plot(game, player_idx, card):
            return False
        player = game.players[player_idx]
        if not game.tap_lands_for_mana(player_idx, card.template.plot_cost,
                                        card_name=card.template.name):
            return False
        # Route the hand -> exile transition through the single zone funnel so
        # any leave-hand / enter-exile triggers fire (CR 603/614).
        game.zone_mgr.move_card(game, card, "hand", "exile", cause="Plot")
        card._plotted = True
        card._plotted_turn = game.turn_number
        game.log.append(
            f"T{game.display_turn} P{player_idx+1}: Plot {card.template.name}")
        return True

    @staticmethod
    def additional_cost(card_or_template):
        """A spell's mandatory additional cost (CR 601.2b, 601.2f), typed at
        load (`CardTemplate.additional_cost`, the activation cost model);
        None when it prints none or only an optional one."""
        template = getattr(card_or_template, 'template', card_or_template)
        return getattr(template, 'additional_cost', None)

    @staticmethod
    def additional_cost_ready(game: "GameState", player_idx: int,
                              card: "CardInstance") -> bool:
        """Can the caster pay this spell's mandatory additional cost now
        (CR 601.2h)? It is part of the total cost whatever route casts the
        spell, a cast without paying its mana cost included (CR 118.9). An
        item the payer does not pay -- an `unpayable` shape, mana or X
        (which the total-cost owner does not add), an item only a permanent
        source pays -- refuses the cast rather than letting it be made for
        free. The cards it takes are the caster's others: the spell is on
        the stack as the cost is paid (CR 601.2a). Life is payable only up
        to the life total (CR 119.4)."""
        cost = CastManager.additional_cost(card)
        if cost is None:
            return True
        if (cost.unpayable or cost.mana.cmc > 0 or cost.x_count
                or cost.tap_self or cost.untap_self or cost.sacrifice_self
                or cost.exile_self or cost.put_counter_kind is not None
                or cost.remove_counter_kind is not None):
            return False
        player = game.players[player_idx]
        if cost.life > player.life:
            return False
        if cost.discard_cards > sum(1 for c in player.hand if c is not card):
            return False
        if cost.exile_from_graveyard_cards > sum(
                1 for c in player.graveyard if c is not card):
            return False
        if cost.sacrifice_type is not None:
            from .activation import ActivationManager
            if not ActivationManager.legal_sacrifice_victims(
                    game, player_idx, card, cost):
                return False
        return True

    @staticmethod
    def _additional_cost_before(game: "GameState", player_idx: int,
                                card: "CardInstance", cost):
        """What the additional cost's audit compares against: the caster's
        life, the rest of its graveyard and hand, and its battlefield, as
        the cast begins. None when the audit is off."""
        from . import rules_audit
        if cost is None or not rules_audit.enabled():
            return None
        p = game.players[player_idx]
        return (p.life, [c for c in p.graveyard if c is not card],
                sum(1 for c in p.hand if c is not card), list(p.battlefield))

    @staticmethod
    def _audit_additional_cost(game: "GameState", player_idx: int,
                               card: "CardInstance", cost, before) -> None:
        """CR 601.2h, restated from the zones: a spell with a mandatory
        additional cost is cast with that cost paid -- the life lost, that
        many of the caster's other cards gone from its hand and graveyard,
        a permanent gone from its battlefield for a sacrifice. Observation
        only."""
        from . import rules_audit
        if before is None:
            return
        life, graveyard, hand, battlefield = before
        p = game.players[player_idx]
        left_graveyard = sum(1 for c in graveyard
                             if all(c is not g for g in p.graveyard))
        hand_now = sum(1 for c in p.hand if c is not card)
        sacrificed = any(all(c is not b for b in p.battlefield)
                         for c in battlefield)
        rules_audit.check(
            "601.2h/additional_cost_paid",
            life - p.life >= cost.life
            and left_graveyard >= cost.exile_from_graveyard_cards
            and hand - hand_now >= cost.discard_cards
            and (cost.sacrifice_type is None or sacrificed),
            f"{card.name} was cast without paying its additional cost",
            game=game)

    @staticmethod
    def _audit_life_paid_is_lost(game: "GameState", player_idx: int,
                                 before, paid: int) -> None:
        """CR 119.4, restated from the player's fields: life paid as a cost
        leaves the life total and counts as life lost this turn.
        Observation only."""
        from . import rules_audit
        if not rules_audit.enabled():
            return
        p = game.players[player_idx]
        life, lost = before
        rules_audit.check(
            "119.4/life_paid_is_lost",
            life - p.life == paid and p.life_lost_this_turn - lost == paid,
            f"P{player_idx+1} paid {paid} life but lost "
            f"{p.life_lost_this_turn - lost} this turn", game=game)

    @staticmethod
    def free_cast_allowed(game: "GameState", player_idx: int,
                          template) -> bool:
        """May this player cast this spell now by a route that skips the
        normal timing check -- a free cast (cascade, suspend, rebound, plot,
        a copy)? A free cast is still a cast (CR 601.2): no cast prohibition
        covers it (CR 101.2) and no printed timing restriction forbids
        casting now (CR 307.1). One owner, asked by `cast_spell` and by each
        route before it moves a card it might not be able to cast."""
        from . import rules_query
        return not (rules_query.cast_prohibited(game, player_idx, template)
                    or rules_query.cast_time_restricted(game, player_idx))

    @staticmethod
    def can_cast_plotted(game: "GameState", player_idx: int,
                         card: "CardInstance") -> bool:
        """A plotted card in exile may be cast (free, as a sorcery) on a turn
        LATER than the one it was plotted on — never the same turn — when
        no cast prohibition or cap covers it (a free cast is still a cast,
        CR 601.2, 101.2)."""
        return (card.zone == "exile"
                and getattr(card, '_plotted', False)
                and card in game.players[player_idx].exile
                and game.turn_number > getattr(card, '_plotted_turn', 10**9)
                and CastManager.free_cast_allowed(game, player_idx,
                                                  card.template))

    @staticmethod
    def cast_plotted(game: "GameState", player_idx: int,
                     card: "CardInstance", targets=None) -> bool:
        """Cast a plotted card from exile for free (CR 702.170). Routes through
        the standard free-cast path so ETB/storm/cascade triggers fire."""
        if not CastManager.can_cast_plotted(game, player_idx, card):
            return False
        if not CastManager.free_cast_allowed(game, player_idx, card.template):
            return False                # it stays plotted in exile
        # Move exile -> hand through the funnel, then cast from hand for free so
        # the standard free-cast path (ETB/storm/cascade wiring) applies.
        game.zone_mgr.move_card(game, card, "exile", "hand", cause="cast plotted")
        card._plotted = False
        card._free_cast_opportunity = True
        return game.cast_spell(player_idx, card, targets=targets, free_cast=True)

    @staticmethod
    def tick_suspend_upkeep(game: "GameState", player_idx: int,
                            after_cast=None) -> None:
        """Remove one time counter from each suspended card controlled by
        player_idx. When the last counter is removed, cast the spell for
        free via the standard cast_spell free-cast path so existing
        cascade / trigger wiring applies uniformly.

        The cast spell stays on the stack: players receive priority and it
        resolves through the runner's one drain, which offers it to the
        other player first (CR 117.3c, 117.4). `after_cast` is that drain:
        each card's trigger casts it, and the spell resolves before the next
        card's trigger does (CR 603.3b), so it runs after each cast.
        """
        player = game.players[player_idx]
        # Copy the list — suspend resolution mutates exile.
        to_tick = [c for c in list(player.exile)
                   if getattr(c, "suspended", False)
                   and c.controller == player_idx]
        for card in to_tick:
            card.suspend_counters = max(0, card.suspend_counters - 1)
            if card.suspend_counters > 0:
                continue
            # Last counter removed: cast for free. A card its owner may not
            # cast now stays exiled (CR 702.62a: "If you don't [cast it], it
            # remains exiled") -- checked before it leaves exile.
            card.suspended = False
            if not CastManager.free_cast_allowed(game, player_idx,
                                                 card.template):
                game.log.append(
                    f"T{game.display_turn} P{player_idx+1}: "
                    f"Suspend {card.template.name} cannot be cast now; it "
                    f"stays exiled")
                continue
            if card in player.exile:
                player.exile.remove(card)
            # Route through the standard free-cast path so cascade /
            # storm / ETB triggers fire via the normal resolver.
            card.zone = "hand"
            player.hand.append(card)
            card._free_cast_opportunity = True
            ok = game.cast_spell(player_idx, card, free_cast=True)
            if not ok:
                # The cast did not happen (no legal target, etc.): the
                # card was not cast, so it remains exiled (CR 702.62a).
                card._free_cast_opportunity = False
                game.zone_mgr.move_card(game, card, "hand", "exile")
                game.log.append(
                    f"T{game.display_turn} P{player_idx+1}: "
                    f"Suspend {card.template.name} fizzles (no cast)")
                continue
            if after_cast is not None:
                after_cast(game)
                if game.game_over:
                    return

    @staticmethod
    def resolve_storm(game: "GameState", source, controller: int,
                      targets=None, *, spell_item: StackItem,
                      copies: int) -> None:
        """A storm trigger resolves (CR 702.40a): it copies the spell once
        for each other spell cast before it this turn -- ``copies``, fixed
        as it was cast -- and puts the copies onto the stack, all at once
        (CR 707.10). Each is then a stack object of its own: it resolves
        alone, with a state-based check before the next (CR 117.3b, 704.3),
        and does not resolve when its every target is gone (CR 608.2b). The
        spell is copied even when it has left the stack, from what it last
        was (`spell_item`, CR 707.10). Their targets are chosen together
        (`_spell_copies`)."""
        if copies <= 0:
            return
        game.log.append(f"T{game.display_turn}: Storm copies: {copies}")
        for copy in CastManager._spell_copies(game, spell_item, copies):
            CastManager._put_copy(game, copy)

    @staticmethod
    def _put_copy(game: "GameState", copy: StackItem) -> None:
        """A copy of a spell is put onto the stack (CR 707.10). It is not
        cast (CR 707.12): no cast trigger, nothing added to the storm
        count."""
        game.stack.push(copy)

    @staticmethod
    def _spell_copies(game: "GameState", item: StackItem,
                      copies: int) -> list:
        """``copies`` copies of the spell ``item`` (CR 707.10): each a new
        object (`_is_spell_copy`: it ceases to exist off the stack, CR
        704.5e) with the spell's copiable values and the choices made as it
        was cast (modes, X). A copy copies the spell's targets, and its
        controller may choose new ones (CR 707.10c). The copies are made
        together, so their targets are chosen together: the controller is
        asked once (`callbacks.choose_copy_targets`) for one entry per
        copy. A choice the spell could not have made (`copy_targets_legal`)
        is refused, and that copy keeps the original's targets. Auditor
        `707.10c/copy_targets`."""
        import dataclasses
        from .cards import CardInstance
        from .stack import snapshot_targets
        asked = None
        if item.targets:
            asked = game.callbacks.choose_copy_targets(
                game, item.controller, item, copies)
        made = []
        for i in range(copies):
            targets = list(item.targets)
            choice = asked[i] if asked and i < len(asked) else None
            if choice is not None and CastManager.copy_targets_legal(
                    game, item, choice):
                targets = list(choice)
            card = CardInstance(template=item.source.template,
                                owner=item.source.owner,
                                controller=item.controller,
                                instance_id=game.next_instance_id(),
                                zone="stack")
            card._game_state = game
            card._is_spell_copy = True
            zones, seqs = snapshot_targets(game, targets)
            copy = dataclasses.replace(item, source=card, targets=targets,
                                       target_zones=zones,
                                       target_entry_seqs=seqs)
            CastManager._audit_copy_targets(game, item, copy)
            made.append(copy)
        return made

    @staticmethod
    def copy_targets_legal(game: "GameState", item: StackItem,
                           targets) -> bool:
        """CR 707.10c: new targets for a copy are ones the spell could have
        chosen. There are as many as the original's, each admitted by the
        spell's target requirements (the legality owner,
        `target_solver.target_admitted`)."""
        from .target_solver import target_admitted
        if len(targets) != len(item.targets):
            return False
        reqs = CastManager.spell_requirements(item.source)
        return all(target_admitted(game, item.controller, reqs, t,
                                   source=item.source) for t in targets)

    @staticmethod
    def _audit_copy_targets(game: "GameState", item: StackItem,
                            copy: StackItem) -> None:
        """CR 707.10c, restated from the copy itself: it has as many targets
        as the spell it copies, each one the spell's requirements admit.
        Observation only."""
        from . import rules_audit
        if not rules_audit.enabled():
            return
        from .target_solver import target_admitted
        reqs = CastManager.spell_requirements(item.source)
        ok = len(copy.targets) == len(item.targets) and all(
            target_admitted(game, item.controller, reqs, t,
                            source=item.source) for t in copy.targets)
        rules_audit.check("707.10c/copy_targets", ok,
                          f"{item.source.name}: copy targets {copy.targets}"
                          f" for {item.targets}", game=game)

    @staticmethod
    def put_cast_triggers(game: "GameState", stack_item: StackItem) -> None:
        """Put the triggered abilities a spell has as it is cast on the stack
        above it (CR 603.3, 601.2i). Cascade (CR 702.85a) is one: its
        trigger carries the spell's mana value as it was cast, so a spell
        countered before the trigger resolves -- on cast by a lock, or later
        -- still cascades at that value."""
        import functools
        card = stack_item.source
        if Keyword.STORM in card.template.keywords:
            # CR 702.40a: one copy for each other spell cast before it this
            # turn; the count already includes this cast.
            game.stack.push(StackItem(
                item_type=StackItemType.TRIGGERED_ABILITY, source=card,
                controller=stack_item.controller, ability=None,
                description="storm",
                effect=functools.partial(
                    CastManager.resolve_storm, spell_item=stack_item,
                    copies=game._global_storm_count - 1)))
        if Keyword.CASCADE not in card.template.keywords:
            return
        game.stack.push(StackItem(
            item_type=StackItemType.TRIGGERED_ABILITY, source=card,
            controller=stack_item.controller, ability=None,
            description="cascade",
            effect=functools.partial(CastManager.resolve_cascade,
                                     mana_value=stack_item.mana_value)))

    @staticmethod
    def resolve_cascade(game: "GameState", source, controller: int,
                        targets=None, *, mana_value: int) -> None:
        """A cascade trigger resolves (CR 702.85a): its controller exiles
        cards from the top of their library until a nonland card of mana
        value less than `mana_value` is exiled, may cast that card without
        paying its mana cost -- onto the stack above the cascade spell, so
        players may respond to it before it resolves (CR 117.3b) -- and
        puts the other exiled cards on the bottom in a random order."""
        player = game.players[controller]
        below = list(game.stack.items)
        cast_before = player.spells_cast_this_turn
        exiled, hit = [], None
        game.log.append(f"T{game.display_turn}: Cascade (CMC < {mana_value})")
        while player.library:
            top = player.library[0]
            game.zone_mgr.move_card(game, top, "library", "exile",
                                    cause=f"cascade ({source.name})")
            exiled.append(top)
            if top.template.is_spell and (top.template.cmc or 0) < mana_value:
                hit = top
                break
        cast = False
        if hit is not None:
            if not (CastManager.free_cast_allowed(game, controller,
                                                  hit.template)
                    and CastManager.additional_cost_ready(game, controller,
                                                          hit)):
                # A hit its caster may not cast now is not cast; it goes
                # to the bottom with the rest.
                game.log.append(
                    f"T{game.display_turn}: Cascade hits {hit.name}, "
                    f"which cannot be cast now")
            else:
                game.log.append(f"T{game.display_turn}: Cascade hits {hit.name}")
                cast = (game.callbacks.decide_offered_cast(game, controller,
                                                           hit)
                        and game.cast_spell(controller, hit, free_cast=True))
        rest = [c for c in exiled if not (cast and c is hit)]
        game.rng.shuffle(rest)
        for c in rest:
            game.zone_mgr.move_card(game, c, "exile", "library",
                                    cause=f"cascade ({source.name})")
        _audit_cascade_hit_cast(game, controller, exiled, rest, below,
                                cast_before)

    @staticmethod
    def cast_is_prohibited(player, template) -> bool:
        """CR 101.2: a cast prohibition covers this spell — one predicate
        for every cast route, paid or free (a free cast is still a cast).
        Delegates to the one read path, engine/rules_query.py."""
        from . import rules_query
        game = getattr(player, "_game", None)
        if game is None:
            return False
        return rules_query.cast_prohibited(game, player.player_idx, template)

    @staticmethod
    def _cast_trigger_pass(game: "GameState", player_idx: int,
                           card: "CardInstance") -> None:
        """The triggers a cast sets off (CR 601.2i, 603.2): prowess-like
        watchers, the cast carrier and the legacy cast branches
        (`resolve_spell_cast_trigger`), and the spell's own "when you cast
        this spell" trigger. One pass, run for every cast -- a spell a
        cast-triggered counter counters as it is cast included (CR 603.3)."""
        card._cast_triggers_passed = getattr(game, "_global_storm_count", 0)
        player = game.players[player_idx]
        template = card.template
        # ── Prowess and prowess-like triggers (generic from oracle) ──
        if not template.is_creature:
            # A creature whose cast triggers the cast carrier takes has its
            # printed pump performed there (unit SG), not by the scan below.
            from .effect_carrier import cast_taken
            taken = cast_taken(player.creatures)
            for creature in player.creatures:
                # Standard prowess keyword
                if Keyword.PROWESS in creature.keywords:
                    creature.temp_power_mod += 1
                    creature.temp_toughness_mod += 1
                    continue
                # Oracle-based prowess variants:
                # "Whenever you cast a noncreature spell, this creature gets +N/+M"
                c_oracle = (creature.template.oracle_text or '').lower()
                if 'noncreature spell' not in c_oracle and 'instant or sorcery' not in c_oracle:
                    continue
                import re
                # Anchor the pump search to the actual "whenever you cast
                # ... spell" triggered-ability CLAUSE (up to the next
                # sentence boundary) rather than the creature's whole
                # oracle text. A creature can print a "+N/+N" elsewhere for
                # an unrelated reason (a delirium condition, an oil-counter
                # static, an anthem for another creature type) alongside a
                # real cast-trigger whose own effect has no P/T component
                # (e.g. Dragon's Rage Channeler's trigger only surveils —
                # its "+2/+2" belongs to a separate Delirium static). Class:
                # >=11 Modern creatures share this "unrelated pump text
                # co-present with a cast trigger" shape; searching the
                # whole blob re-applies that unrelated bonus on every spell
                # cast instead of leaving it to the static/condition that
                # actually grants it.
                trigger_clause = next(
                    (m.group(0) for m in re.finditer(
                        r'whenever you cast[^.]*?'
                        r'(?:noncreature spell|instant or sorcery)[^.]*\.',
                        c_oracle,
                    )),
                    None,
                )
                if trigger_clause is None:
                    continue
                if creature.instance_id not in taken:
                    pump = re.search(r'gets?\s+\+(\d+)/\+(\d+)',
                                     trigger_clause)
                    if pump:
                        creature.temp_power_mod += int(pump.group(1))
                        creature.temp_toughness_mod += int(pump.group(2))
                    elif re.search(r'gets?\s+\+(\d+)/\+0', trigger_clause):
                        m = re.search(r'gets?\s+\+(\d+)/\+0', trigger_clause)
                        creature.temp_power_mod += int(m.group(1))
                # Delirium — check actual GY card types via _has_delirium()
                # _dynamic_base_power() already scales to 3 with delirium; we also
                # need to grant FLYING as a keyword so combat logic sees it.
                if getattr(creature.template, 'has_delirium', False) and hasattr(creature, '_has_delirium'):
                    if creature._has_delirium():
                        if Keyword.FLYING not in creature.keywords:
                            creature.keywords.add(Keyword.FLYING)

                # Surveil-on-noncreature-spell-cast (DRC, Lightshell Duo,
                # Garland) moved to resolve_spell_cast_trigger so the same
                # generic dispatch handles spell-cast surveil AND land-ETB
                # surveil. See R3 in
                # docs/history/audits/2026-05-16_rules_audit.md.

        # Generic oracle-text-based spell-cast triggers (incl. surveil)
        from .oracle_resolver import resolve_spell_cast_trigger
        resolve_spell_cast_trigger(game, player_idx, card)

        # The spell's OWN "When you cast this spell, <effect>" trigger
        # (CR 601.2i) — distinct from the watcher triggers above. Powers the
        # Eldrazi ramp/interaction suite (Sowing Mycospawn land search,
        # Devourer/Ugin exile a colored permanent on cast).
        from .oracle_resolver import resolve_self_cast_trigger
        resolve_self_cast_trigger(game, player_idx, card)

    @staticmethod
    def cast_spell(game: "GameState", player_idx: int, card: "CardInstance",
                   targets=None, free_cast: bool = False) -> bool:
        """Cast a spell: pay costs and put on stack. free_cast skips mana payment."""
        player = game.players[player_idx]
        template = card.template
        # The mana spent on this cast is what the payment owner takes from
        # here on (CR 601.2h; `StackItem.mana_spent`).
        paid_before = getattr(game, "mana_paid_total", 0)
        # What a trigger that triggers while this spell is cast goes above
        # (`Stack.below_waiting_triggers`, CR 603.3).
        stack_depth = len(game.stack.items)

        # CR 111.2 — tokens are never castable, free_cast included.
        if getattr(card, 'is_token', False):
            return False

        if not free_cast and not game.can_cast(player_idx, card):
            return False
        if free_cast and not CastManager.free_cast_allowed(
                game, player_idx, card.template):
            return False
        # CR 601.2c: each target is a legal choice for one of the spell's
        # requirements; a cast at any other is refused whole, before
        # anything is paid.
        if targets and not CastManager.targets_admitted(game, player_idx,
                                                        card, targets):
            return False
        # CR 601.2c: the caster announces a target for every target the
        # spell requires. One the casting path left unchosen is asked of
        # the caster; with none chosen the spell is not cast.
        announced = CastManager.announced_targets(game, player_idx, card,
                                                  targets)
        if announced is None:
            return False
        if announced != list(targets or []):
            targets = announced
        # CR 601.2f-h: the additional cost is part of the total cost. Its
        # payability was ruled on (can_cast; here for a free cast, CR
        # 118.9), and a sacrifice's victim is chosen before anything is
        # paid, so a refusal leaves nothing half-paid.
        from .activation import ActivationManager
        additional = CastManager.additional_cost(card)
        victim = None
        if additional is not None:
            if free_cast and not CastManager.additional_cost_ready(
                    game, player_idx, card):
                return False
            if additional.sacrifice_type is not None:
                victim = ActivationManager.cost_victim(game, player_idx,
                                                       card, additional)
                if victim is None:
                    return False
        additional_before = CastManager._additional_cost_before(
            game, player_idx, card, additional)

        # Pay mana cost (unless free cast)
        evoked = False
        dashed = False
        warped = False
        spectacled = False
        madnessed = False
        # Harmonize (CR 702.180): cast from the graveyard for its own cost;
        # the reduction a tapped creature gives beyond the cost's generic
        # part lowers the X paid on top of it.
        harmonized = (not free_cast) and CastManager.harmonize_route(card)
        harmonize_leftover = 0
        if not free_cast:
            untapped = player.untapped_mana_capacity() + player.mana_pool.total() + player._tron_mana_bonus()

            # Madness (CR 702.35b): the card sits in exile in the offer
            # window its madness trigger opens as it resolves; it is cast
            # for the madness cost and no other alternative-cost route
            # applies.
            madnessed = (template.madness_cost is not None
                         and card.zone == "exile"
                         and getattr(card, '_madness_pending', False))

            # Warp (CR 702.185a): cast from hand for the warp cost instead
            # of the mana cost; the permanent is exiled at the beginning of
            # the next end step. Used when the mana cost is unaffordable.
            # The warp_cost was parsed at load time, so no oracle-substring
            # re-parsing here.
            if (template.warp_cost is not None
                    and card.zone == "hand"
                    and not dashed):
                can_normal = untapped >= template.mana_cost.cmc
                can_warp = untapped >= template.warp_cost.cmc
                if not can_warp and not can_normal:
                    return False
                # Prefer Warp only when normal cost is unaffordable
                if can_warp and not can_normal:
                    warped = True

            # Spectacle (CR 702.131): use spectacle cost when an opponent lost
            # life this turn and the player cannot afford the normal cost —
            # or when spectacle is strictly cheaper than the normal cost.
            if (template.spectacle_cost is not None and not warped
                    and not madnessed):
                opp_lost_life_s = any(
                    game.players[i].life_lost_this_turn > 0
                    for i in range(len(game.players))
                    if i != player_idx
                )
                can_normal_sp = untapped >= template.mana_cost.cmc
                can_spectacle = (
                    opp_lost_life_s
                    and untapped >= template.spectacle_cost.cmc
                    and CastManager._can_pay_colored_pips(
                        game, player_idx, player.untapped_lands,
                        template.spectacle_cost)
                )
                if can_spectacle and not can_normal_sp:
                    spectacled = True
                elif (can_spectacle and can_normal_sp
                      and template.spectacle_cost.cmc < template.mana_cost.cmc):
                    spectacled = True

            # Decide whether to use Dash (e.g., Ragavan)
            # Dash strategy: use Dash when...
            #   1) We can't afford the normal cost but can afford Dash
            #   2) Opponent has removal-heavy hand (we want to protect Ragavan)
            #   3) We want haste for an immediate attack
            # Don't Dash when...
            #   1) We want a permanent body and opponent has few threats
            #   2) We're low on mana and Dash costs more than normal
            if template.dash_cost is not None and not madnessed:
                can_normal = untapped >= template.mana_cost.cmc
                can_dash = untapped >= template.dash_cost.cmc

                if not can_dash and not can_normal:
                    return False

                dashed = game.callbacks.should_dash(game, player_idx, card, can_normal, can_dash)

            # Check if we should cast via Escape (from graveyard)
            escaped = False
            if card.zone == "graveyard" and template.escape_cost is not None:
                # The escape cost's "exile N other cards from your graveyard"
                # (CR 702.138a) is paid with the rest of the cost, below,
                # from the cards its caster chooses.
                if sum(1 for c in player.graveyard if c is not card) \
                        < template.escape_exile_count:
                    return False
                escaped = True
                game.log.append(f"T{game.display_turn} P{player_idx+1}: "
                               f"Escape {card.name} (exile {template.escape_exile_count} cards)")

            # Evoke (CR 702.74a): the controller's choice whenever the
            # printed evoke cost can be paid, whatever the mana cost and
            # whatever the enter trigger could target (see `can_cast`).
            should_evoke = (
                not dashed and not escaped and not spectacled
                and not madnessed
                and template.evoke_cost is not None
                and CastManager.evoke_payable(game, player_idx, card)
                and game.callbacks.should_evoke(game, player_idx, card)
            )

            # Kicker (CR 702.33): an optional ADDITIONAL cost on a normal
            # cast — never on an alternative-cost cast (dash/escape/evoke/
            # madness/spectacle). The AI returns how many times to kick
            # (1 for kicker, up to affordability for multikicker); the
            # engine clamps to the mana actually available after the base.
            kick_count = 0
            if (template.kicker_cost is not None and not should_evoke
                    and not dashed and not escaped and not spectacled
                    and not madnessed):
                _sk = getattr(game.callbacks, 'should_kick', None)
                want = _sk(game, player_idx, card) if _sk else 0
                kc = template.kicker_cost.cmc
                if want > 0 and kc > 0 and untapped >= template.mana_cost.cmc:
                    affordable = int((untapped - template.mana_cost.cmc) // kc)
                    kick_count = min(want, affordable)
                    if not template.multikicker:
                        kick_count = min(kick_count, 1)
                    kick_count = max(0, kick_count)
            card._kick_count = kick_count
            if should_evoke:
                # Pay the printed evoke cost (CR 601.2f-h): its mana, and
                # for an exile cost the card the controller picks among
                # those the cost may take; declining that pick casts
                # nothing.
                exiled = None
                if template.evoke_exile_color is not None:
                    exiled = CastManager._choose_exile_from_hand(
                        game, player_idx, card,
                        CastManager.evoke_exile_candidates(player, card))
                    if exiled is None:
                        return False
                if (template.evoke_cost.cmc > 0
                        and not game.tap_lands_for_mana(
                            player_idx, template.evoke_cost,
                            card_name=template.name)):
                    return False
                if exiled is not None:
                    game.zone_mgr.move_card(game, exiled, "hand", "exile",
                                            cause=f"evoke {template.name}")
                evoked = True
                paid = (f"exile {exiled.name}" if exiled is not None
                        else f"pays {template.evoke_cost}")
                game.log.append(f"T{game.display_turn} P{player_idx+1}: "
                                f"Evoke {card.name} ({paid})")

            # Delve: exile cards from graveyard to reduce generic mana cost
            delve_exiled = 0
            if (template.has_delve and not evoked and not dashed
                    and not escaped and not madnessed):
                colored_cost = (template.mana_cost.white + template.mana_cost.blue +
                               template.mana_cost.black + template.mana_cost.red +
                               template.mana_cost.green)
                generic_portion = max(0, template.mana_cost.cmc - colored_cost)
                exile_targets = [c for c in player.graveyard if c != card]
                delve_exiled = min(len(exile_targets), generic_portion)
                # Exile least valuable cards first
                exile_targets.sort(key=lambda c: c.template.cmc)
                delved_spells = 0
                # CR 702.66a: delve exiles them as one cost payment -- one
                # event (`zone_events`), through the zone funnel.
                from .zone_events import event as _zone_event
                with _zone_event(game):
                    for i in range(delve_exiled):
                        ex = exile_targets[i]
                        game.zone_mgr.move_card(game, ex, "graveyard", "exile",
                                                cause=f"delve ({card.name})")
                        if ex.template.is_instant or ex.template.is_sorcery:
                            delved_spells += 1
                # Store count for Murktide Regent ETB (+1/+1 per delved spell)
                card._delved_spells = delved_spells
                if delve_exiled > 0:
                    game.log.append(f"T{game.display_turn} P{player_idx+1}: "
                                   f"Delve {delve_exiled} cards for {card.name}")

            # Pay mana
            if madnessed:
                # Pay the madness cost (CR 702.35b) instead of the mana
                # cost. A zero cost ("Madness {0}") pays trivially.
                if not game.tap_lands_for_mana(player_idx, template.madness_cost,
                                                 card_name=template.name):
                    return False
            elif spectacled:
                # Pay Spectacle cost (CR 702.131) instead of normal cost
                if not game.tap_lands_for_mana(player_idx, template.spectacle_cost,
                                                 card_name=template.name):
                    return False
                game.log.append(
                    f"T{game.display_turn} P{player_idx+1}: "
                    f"Spectacle {card.name} (pays {template.spectacle_cost})")
            elif warped:
                # Pay Warp cost instead of normal cost
                if not game.tap_lands_for_mana(player_idx, template.warp_cost,
                                                 card_name=template.name):
                    return False
                game.log.append(
                    f"T{game.display_turn} P{player_idx+1}: "
                    f"Warp {card.name} (pays {template.warp_cost})")
            elif escaped:
                # Pay escape cost using the template's ManaCost directly —
                # no per-card hardcoding; colour pips verified by can_cast.
                if not game.tap_lands_for_mana(player_idx, template.escape_cost,
                                                 card_name=template.name):
                    return False
            elif dashed:
                # Pay dash cost using the template's ManaCost directly —
                # no per-card hardcoding; colour pips verified by can_cast.
                if not game.tap_lands_for_mana(player_idx, template.dash_cost,
                                                 card_name=template.name):
                    return False
            elif harmonized:
                # CR 702.180a/b: the harmonize cost, its generic part
                # reduced by the power of the creature its caster taps.
                tapper = game.callbacks.choose_harmonize_tapper(
                    game, player_idx, card,
                    CastManager.harmonize_tappers(game, player_idx))
                if tapper is not None and (
                        tapper.tapped or tapper.controller != player_idx
                        or not tapper.template.is_creature):
                    tapper = None
                power = (tapper.power or 0) if tapper is not None else 0
                if not game.tap_lands_for_mana(
                        player_idx,
                        CastManager.reduced_generic(template.harmonize_cost,
                                                    power),
                        card_name=template.name):
                    return False
                if tapper is not None:
                    tapper.tapped = True
                harmonize_leftover = max(
                    0, power - template.harmonize_cost.generic)
                game.log.append(
                    f"T{game.display_turn} P{player_idx+1}: Harmonize "
                    f"{card.name} (pays {template.harmonize_cost}"
                    + (f", taps {tapper.name} for {power}"
                       if tapper is not None else "") + ")")
            elif not evoked:
                # An alternative cost that exiles a card from hand (CR
                # 118.9), paid instead of the mana cost when the controller
                # chooses it (`should_exile_instead_of_paying`, told whether
                # the mana cost can be paid) with the card they pick; with
                # no payable mana cost, declining the pick casts nothing.
                force_cast = False
                alt_candidates = CastManager.alternative_exile_candidates(
                    game, player_idx, card)
                if alt_candidates:
                    can_pay_mana = CastManager.mana_payable(
                        game, player_idx, template.mana_cost)
                    ask = getattr(game.callbacks,
                                  "should_exile_instead_of_paying", None)
                    if (ask(game, player_idx, card, can_pay_mana)
                            if ask is not None else not can_pay_mana):
                        exiled = CastManager._choose_exile_from_hand(
                            game, player_idx, card, alt_candidates)
                        if exiled is not None:
                            game.zone_mgr.move_card(
                                game, exiled, "hand", "exile",
                                cause=f"alternative cost of {template.name}")
                            force_cast = True
                            game.log.append(
                                f"T{game.display_turn} P{player_idx+1}: "
                                f"Pay alternate cost: exile {exiled.name} for {template.name}")
                        elif not can_pay_mana:
                            return False

                if not force_cast:
                    # Delve: pay reduced cost if we exiled cards
                    if delve_exiled > 0:
                        from .mana import ManaCost
                        reduced_generic = max(0, template.mana_cost.generic - delve_exiled)
                        delve_cost = ManaCost(
                            white=template.mana_cost.white,
                            blue=template.mana_cost.blue,
                            black=template.mana_cost.black,
                            red=template.mana_cost.red,
                            green=template.mana_cost.green,
                            colorless=template.mana_cost.colorless,
                            generic=reduced_generic,
                            hybrid=list(template.mana_cost.hybrid),
                        )
                        if not game.tap_lands_for_mana(player_idx, delve_cost,
                                                         card_name=template.name):
                            return False
                    else:
                        # CR 702.33a: a printed flashback cast from the
                        # graveyard pays the FLASHBACK cost — its mana
                        # component, which is empty for a sacrifice-only
                        # cost — never the printed mana cost.  The same
                        # predicate `can_cast` gated on, so legality and
                        # payment agree.  (Every graveyard cast used to
                        # pay the printed cost: Flashback {G} paid {1}{R},
                        # and a sacrifice-only flashback tapped a land on
                        # top of the sacrifice.)
                        _base_cost = (CastManager._flashback_mana_cost(template)
                                      if CastManager._pays_printed_flashback_cost(card)
                                      else template.mana_cost)
                        # Kicker (CR 702.33) is an ADDITIONAL cost: the base
                        # PLUS the kicker cost, once (kicker) or kick_count
                        # times (multikicker). The AI already checked
                        # affordability; the combined cost is paid here.
                        if kick_count > 0 and template.kicker_cost is not None:
                            _pre_kick_cmc = _base_cost.cmc
                            _base_cost = CastManager._add_kicker(
                                _base_cost, template.kicker_cost, kick_count)
                            from .rules_audit import enabled as _ao, check as _ac
                            if _ao():
                                _ac("702.33/kicked_cost_paid",
                                    _base_cost.cmc == _pre_kick_cmc
                                    + kick_count * template.kicker_cost.cmc,
                                    f"{template.name}: kicked x{kick_count} but the "
                                    f"paid cost is {_base_cost.cmc}, not base+kicker",
                                    game=game)
                        # A discount for a chosen target (CR 601.2c, 601.2f):
                        # the cost handed to payment is the printed cost less
                        # what the targets earn (`target_cost_reduction`).
                        if template.target_cost_reduction:
                            from .oracle_resolver import target_cost_reduction
                            _printed_generic = _base_cost.generic
                            _td = target_cost_reduction(
                                game, player_idx, template, targets)
                            if _td:
                                import dataclasses as _dc
                                _base_cost = _dc.replace(
                                    _base_cost,
                                    generic=max(0, _base_cost.generic - _td))
                            CastManager._audit_target_discount(
                                game, player_idx, template, targets,
                                _printed_generic, _base_cost.generic)
                        # Phyrexian mana (CR 107.4f): 2 life instead of one
                        # mana of the pip's colour.  Waive the FEWEST pips
                        # that make the rest payable — chosen by the same
                        # helper `can_cast` uses, so legality and payment
                        # cannot disagree — and pay the genuine remainder,
                        # keeping the non-Phyrexian coloured pips intact
                        # ({W}{U}{B/P}{R}{G} must still tap WURG).
                        waived = CastManager._choose_phyrexian_waiver(
                            game, player_idx, _base_cost)
                        life_cost = 2 * sum(waived.values()) if waived else 0
                        residual = CastManager._cost_without_pips(
                            _base_cost, waived)
                        # The mana first, then the life: a refused mana
                        # payment leaves nothing to give back. Paying life
                        # is losing it (CR 119.4), through the life owner.
                        if not game.tap_lands_for_mana(
                                player_idx, residual,
                                card_name=template.name):
                            return False
                        if life_cost:
                            from . import damage as _damage
                            before = (player.life, player.life_lost_this_turn)
                            _damage.lose_life(game, player_idx, life_cost)
                            CastManager._audit_life_paid_is_lost(
                                game, player_idx, before, life_cost)
                            game.log.append(
                                f"T{game.display_turn} P{player_idx+1}: "
                                f"Pay {life_cost} life (Phyrexian mana) for "
                                f"{template.name}")

        # Remove from zone and track cast-from-graveyard for flashback exile
        cast_with_flashback = False
        owner_exile = game.players[card.owner].exile
        if card in owner_exile:
            # An exiled card is in its owner's exile (CR 400.3), whoever
            # casts it under a permission.
            owner_exile.remove(card)
            # CR 400.7: the spell is a new object; a permission that named
            # the exiled card no longer names it.
            game.continuous_effects.forget_object(card.instance_id)
        elif card in game.players[card.owner].sideboard:
            # A card brought into the game from outside it (CR 400.11b),
            # cast under the permission that names it, which the play
            # spends ("you may play a card ...": one play).
            CastManager._audit_from_outside_the_game(game, player_idx, card)
            game.players[card.owner].sideboard.remove(card)
            game.continuous_effects.spend_play(card.instance_id)
        elif card in player.hand:
            player.hand.remove(card)
        elif card in player.graveyard:
            player.graveyard.remove(card)
            # CR 601.2a: casting it moves it from the graveyard to the
            # stack -- a card leaving a graveyard (`zone_events`).
            from .zone_events import record as _record_move
            _record_move(game, card, "graveyard", card.owner, "stack",
                         card.owner)
            # If cast from GY via flashback (not escape), mark for exile after resolution
            if card.has_flashback and not (escaped if not free_cast else False):
                cast_with_flashback = True
                _audit_flashback_grant(game, card)
                # Pay flashback additional cost (sacrifice a {subtype}) —
                # typed `flashback_sacrifice_subtype` (parse-once; the AI
                # prices the same land through ai/land_denial).
                # can_cast already guarantees a matching land exists.
                needed = getattr(template, 'flashback_sacrifice_subtype', None)
                if needed:
                    sac = next((
                        l for l in player.lands
                        if needed in [s.lower() for s in (l.template.subtypes or [])]
                        or needed in (l.template.name or '').lower()
                    ), None)
                    if sac is not None:
                        game.zone_mgr.move_card(game, sac, "battlefield",
                                                "graveyard")
                        game.log.append(
                            f"T{game.display_turn} P{player_idx+1}: "
                            f"Flashback {template.name} — sacrifice {sac.name}")
        # The cost items paid from the caster's other cards and life, now
        # that the spell has left its zone (CR 601.2a, 601.2h): an escape's
        # other cards and the additional cost, through the payer
        # activations use.
        if not free_cast and escaped and template.escape_exile_count:
            from .zone_events import event as _zone_event
            with _zone_event(game):          # one cost payment, one event
                for ex in ActivationManager.graveyard_exile_payment(
                        game, player_idx, template.escape_exile_count,
                        source=card):
                    game.zone_mgr.move_card_to_exile(
                        game, ex, cause=f"escape cost ({card.name})")
        if additional is not None:
            ActivationManager.pay_resource_costs(
                game, player_idx, additional, victim,
                cause=f"additional cost ({card.name})",
                life_note=f"{card.name} additional cost")
            CastManager._audit_additional_cost(game, player_idx, card,
                                               additional, additional_before)
        # CR 702.88a (and every other "if this spell was cast from your
        # X" replacement): the zone a spell was cast FROM is part of how
        # it was cast, so record it before the stack move overwrites it.
        card._cast_from_zone = card.zone
        card.zone = "stack"
        card._cast_with_flashback = cast_with_flashback
        card._cast_with_harmonize = harmonized
        card._evoked = evoked  # Track for sacrifice after ETB
        card._dashed = dashed  # Track for haste + return to hand at end of turn
        card._escaped = getattr(card, '_escaped', False) or (escaped if not free_cast else False)  # Track for sacrifice-unless-escaped
        card._warped = warped  # Track for exile at beginning of next end step
        card._madness = madnessed  # Cast via the madness route (CR 702.35b)
        card._madness_pending = False  # The exile offer window is consumed
        if madnessed:
            _audit_madness_cast(game, card)
        # Turn-scoped budget for `_eval_evoke`: each removal-class
        # evoke ramps the cost of the next one. Increment at cast
        # time (not on resolve) — even a fizzling evoke pitches the
        # support card, so the budget should be debited regardless.
        if evoked and 'removal' in getattr(template, 'tags', set()):
            player.removal_evokes_resolved_this_turn += 1

        # Calculate X value for X-cost spells
        x_value = 0
        if template.x_cost_data and not free_cast and not evoked:
            x_info = template.x_cost_data
            # X = (total mana available) / multiplier
            # For XX spells, X = mana / 2; for X spells, X = mana
            available_for_x = player.untapped_mana_capacity() + player.mana_pool.total() + player._tron_mana_bonus()
            x_value = (available_for_x + harmonize_leftover) // x_info["multiplier"]
            # AI chooses optimal X based on typed fields:
            if getattr(template, 'stax_class', None) == 'chalice':
                # Hate permanent (Chalice-style): pick X to maximize NET
                # disruption = opp_count(X) − my_count(X). Counting only
                # opp's CMCs (audit F-R3-1's first pass) picks the CMC
                # with the most opp spells, even when that CMC is also
                # where our own deck lives. Azorius vs Boros at X=2
                # locks 12 Boros spells but also all 13 of Azorius's
                # own counters — net −1. The symmetric formulation
                # charges both sides and picks the CMC that costs them
                # more than it costs us.
                #
                # Our side: library + hand (what we still might cast).
                # Opp side: library only (we don't see their hand).
                opp = game.players[1 - player_idx]
                opp_cmcs = {}
                for c in opp.library:
                    if not c.template.is_land:
                        cm = c.template.cmc or 0
                        opp_cmcs[cm] = opp_cmcs.get(cm, 0) + 1
                my_cmcs = {}
                for zone in (player.library, player.hand):
                    for c in zone:
                        if c.instance_id == card.instance_id:
                            continue
                        if not c.template.is_land:
                            cm = c.template.cmc or 0
                            my_cmcs[cm] = my_cmcs.get(cm, 0) + 1
                # Candidate X values: union of both sides' CMCs, capped
                # at available mana. X=0 is always castable.
                candidate_cmcs = (set(opp_cmcs) | set(my_cmcs))
                candidates = [
                    (opp_cmcs.get(cm, 0) - my_cmcs.get(cm, 0), cm)
                    for cm in candidate_cmcs if cm <= x_value
                ]
                if candidates:
                    # max net; tiebreak by lower CMC (cheaper for us to
                    # float mana around a low-X lock).
                    best_net, best_cmc = max(candidates,
                                              key=lambda nc: (nc[0], -nc[1]))
                    x_value = best_cmc
                elif x_value >= 1:
                    x_value = 1  # fallback when no data
            elif getattr(template, 'has_mana_value_wipe', False):
                # Scaling board-wipe-by-X (Wrath of the Skies pattern):
                # "Destroy each artifact, creature, and enchantment with
                # mana value less than or equal to the amount of {E} paid
                # this way." Delegate to the module-level
                # `pick_wipe_x_value` helper so the AI scoring layer can
                # consult the SAME picker via the same code path. Score
                # by VALUE, not count — killing Cranial Plating (CMC 2)
                # is worth ~10× killing Memnite (CMC 0); see
                # `pick_wipe_x_value` docstring + audit F-Wrath-X.
                best_x, _, _ = pick_wipe_x_value(
                    game, player_idx, int(x_value)
                )
                x_value = best_x
            elif getattr(template, 'x_creature_tutor_data', None):
                # X-cost creature tutor (Green Sun's Zenith shape): the
                # resolver fetches the highest-mana-value candidate within
                # X, so every point of X above the best fetchable target's
                # cost is mana buying nothing. Delegate to the module-level
                # `pick_creature_tutor_x_value` — the AI scoring layer
                # (`ai/ev_player.py::_gate_x_tutor_payoff`) consults the
                # SAME picker — which chooses the cheapest X that still
                # delivers the best target (never X=4 for a 1-drop).
                best_x, _target, _top = pick_creature_tutor_x_value(
                    game, player_idx, int(x_value), template
                )
                x_value = best_x
            elif Keyword.SUNBURST in template.keywords:
                # CR 107.3, 702.44a: X is mana spent, and sunburst counts its
                # colours; the caster chooses it (the X channel), within
                # what it can pay. No choice leaves the most it can pay.
                _choose = getattr(game.callbacks, 'choose_x', None)
                chosen = (_choose(game, player_idx, card, int(x_value))
                          if _choose is not None else None)
                if chosen is not None:
                    x_value = max(int(x_info.get('min_x', 0) or 0),
                                  min(int(x_value), int(chosen)))
            elif (getattr(template, 'has_converge', False)
                  and (getattr(template, 'can_destroy_nonland_permanent', False)
                       or getattr(template, 'can_exile_permanent', False))):
                # Converge target-removal (Prismatic Ending shape): the
                # resolver's condition is gated by colors of mana spent,
                # not raw mana — "pay max affordable" (the default below)
                # can pour mana into an X that still reaches nothing.
                # Delegate to the module-level `pick_converge_x_value` —
                # the AI's proactive-cast gate
                # (`ai/ev_player.py::EVPlayer._has_high_threat_target`)
                # consults the SAME picker.
                best_x, _target = pick_converge_x_value(
                    game, player_idx, int(x_value), template
                )
                x_value = best_x
            elif (getattr(template, 'targeted_removal_data', None) or {}).get('mv') == 'x' \
                    and targets:
                # X-bound targeted removal: X is what the chosen target
                # needs (CR 601.2b — X must reach the target's mana value;
                # every point above it is mana buying nothing). Capped at
                # the affordable X the legality check already applied.
                need = 0
                for tid in targets:
                    tgt = game.get_card_by_id(tid)
                    if tgt is not None:
                        need = max(need, tgt.template.cmc or 0)
                x_value = max(int(x_info.get('min_x', 0) or 0), min(int(x_value), need))
            # +1/+1 counter creatures: use max mana (Ballista-style)
            # (default x_value is already max)
            # Pay the actual X cost (less what a harmonize tap reduced it by)
            actual_cost = max(0, x_value * x_info["multiplier"]
                              - harmonize_leftover)
            remaining = actual_cost
            # Pay from mana pool first
            from_pool = min(player.mana_pool.total(), remaining)
            if from_pool > 0:
                to_remove = from_pool
                for attr in ["colorless", "green", "red", "black", "blue", "white"]:
                    avail = getattr(player.mana_pool, attr)
                    take = min(avail, to_remove)
                    if take > 0:
                        setattr(player.mana_pool, attr, avail - take)
                        to_remove -= take
                    if to_remove <= 0:
                        break
                remaining -= from_pool
            # A spell that counts the colours spent on it -- converge,
            # sunburst (CR 702.44a) -- is paid from lands that contribute a
            # NEW colour first, maximising distinct colours paid. Any other
            # X is paid by the payment owner below.
            xpay_colors = set(getattr(game, '_last_colors_spent', set()))
            is_converge = (getattr(template, 'has_converge', False)
                           or Keyword.SUNBURST in template.keywords)
            lands_pool = list(player.untapped_lands)
            while is_converge and remaining > 0 and lands_pool:
                if is_converge:
                    # MRV-style: prefer lands that produce a color we haven't
                    # spent yet.  Routes through `_effective_produces_mana` so
                    # Leyline / dynamic mana abilities (E1: Mox Opal
                    # metalcraft) feed Converge correctly.
                    lands_pool.sort(
                        key=lambda l: -len(
                            (set(game._effective_produces_mana(player_idx, l) or [])
                             & set("WUBRG")) - xpay_colors
                        )
                    )
                land = lands_pool.pop(0)
                land.tapped = True  # owner-proxy-allow: the converge/X payer picks colours to maximise; its per-source cost moves into the shared spend funnel in unit MA-1
                coloured = False
                # E1: one tap yields every unit the land produces.
                from .mana_payment import ManaPayment as _MP
                for options in _MP.land_mana_units(game, player_idx, land):
                    if remaining <= 0:
                        break
                    remaining -= 1
                    if is_converge:
                        # A new COLOUR: colourless is none (CR 105.1).
                        new_cols = [c for c in options
                                    if c in "WUBRG" and c not in xpay_colors]
                        pick = new_cols[0] if new_cols else (
                            options[0] if options else 'C')
                    else:
                        pick = options[0] if options else 'C'
                    if pick and pick != 'C':
                        xpay_colors.add(pick)
                        coloured = True
                # A land that deals damage when tapped for coloured mana
                # deals it here as in every payment (`ManaPayment.
                # tap_lands_for_mana`), through the damage owner.
                if coloured and land.template.tap_damage > 0:
                    from .damage import deal_damage
                    deal_damage(land, player, land.template.tap_damage)
            # The rest -- all of it for a spell that does not count colours --
            # is paid by the payment owner from every source it spends: lands
            # with their conditional bonuses (Tron), mana rocks, dorks, a
            # source sacrificed for mana (CR 601.2h, 605.3a). X was chosen
            # from that same capacity, so no part of it is paid for free.
            from .mana import ManaCost as _MC
            from .mana_payment import ManaPayment as _MPay
            owed = max(0, remaining)
            if owed and _MPay.tap_lands_for_mana(game, player_idx,
                                                 _MC(generic=owed),
                                                 card_name=card.name):
                xpay_colors |= set(getattr(game, '_last_colors_spent', set()))
                remaining = 0
            CastManager._audit_x_paid(game, card, x_value, remaining)
            # Surface the updated color set for the stack item / Converge resolvers
            game._last_colors_spent = xpay_colors
            # The mana the X took from the pool and the lands (CR 601.2h);
            # the payment owner counts what it paid itself.
            _MPay._record_paid(game, actual_cost - owed)

        # CR 608.2b / 400.7 support: snapshot what each card target is
        # at cast time -- its zone (battlefield for removal, stack for
        # counterspells, graveyard for reanimation) and a permanent's
        # battlefield entry. ResolutionManager re-checks target legality
        # on resolution against this snapshot. Player-target markers
        # (negative ids) have nothing to snapshot.
        from .stack import snapshot_targets
        target_zones, target_entry_seqs = snapshot_targets(game, targets)

        stack_item = StackItem(
            item_type=StackItemType.SPELL,
            source=card,
            controller=player_idx,
            targets=targets or [],
            target_zones=target_zones,
            target_entry_seqs=target_entry_seqs,
            x_value=x_value,
            # Propagate the evoke flag so StackItem.evoked mirrors
            # card._evoked — replay logging and any future code that
            # reads item.evoked (e.g. triggered-ability dispatch) sees
            # True when the spell was cast for its evoke cost.
            evoked=evoked,
            # How many times the spell was kicked (CR 702.33); the kicked
            # payoff clause resolves only when > 0.
            kick_count=locals().get('kick_count', 0) or 0,
            # Snapshot the colors actually spent for Converge ("number of
            # colors of mana spent to cast this spell"). Populated by the
            # most recent tap_lands_for_mana() call; empty for free casts.
            colors_spent=set(getattr(game, '_last_colors_spent', set())),
        )
        # Rules audit (CR 601.2c / 702.11d / 702.16b): every battlefield
        # target chosen at cast is one this spell may target. Observes only.
        from .rules_audit import enabled as _audit_on
        if _audit_on():
            # CR 101.2: a player under a turn-scoped cast prohibition cast
            # no spell it covers (restated from the player's flags, not the
            # can_cast gate).
            from .rules_audit import check as _audit_check
            _caster = game.players[player_idx]
            _ptypes = getattr(_caster, 'spell_types_prohibited_this_turn', ())
            _covered = (getattr(_caster, 'silenced_this_turn', False)
                        or ('noncreature' in _ptypes and CardType.CREATURE not in template.card_types)
                        or ('creature' in _ptypes and CardType.CREATURE in template.card_types))
            _audit_check("101.2/cast_prohibition", not _covered,
                         f"{card.name} cast by P{player_idx+1} under a cast prohibition",
                         game=game)
            # CR 723.1: once the turn has been ended nothing more is cast.
            _audit_check("723.1/cast_after_turn_end",
                         not getattr(game, 'end_turn_requested', False),
                         f"{card.name} cast after the turn was ended", game=game)
            # CR 101.2 / 307.1: no printed restriction on when players may
            # cast covers this cast.
            _audit_cast_timing(game, player_idx, card)
            # CR 101.2: no spell is cast beyond a turn-scoped cap.
            _audit_cast_limit(game, player_idx, card)
            # CR 601.2c: every target the spell requires was chosen.
            _audit_required_targets_chosen(game, card, targets)
        if _audit_on() and targets:
            from .rules_audit import check as _audit_check
            from .target_solver import can_be_targeted as _cbt
            for _tid in targets:
                _tgt = game.get_card_by_id(_tid) if isinstance(_tid, int) else None
                if _tgt is not None and _tgt.zone == "battlefield":
                    _audit_check("601.2c/cast_target", _cbt(_tgt, card, player_idx),
                                 f"{card.name} cast at {_tgt.name}, which it may not target",
                                 game=game)
            # CR 601.2c, restated from the card's other parse (the effect
            # grammar's typed slot): a spell whose one target slot is an
            # object on the battlefield (or "any target") is never cast at
            # a card in a graveyard.
            _host = (template.effects.spell(0)
                     if template.is_instant or template.is_sorcery else None)
            if _host is not None and len(_host.targets) == 1 \
                    and _host.targets[0].zone in ("battlefield", "any"):
                for _tid in targets:
                    _tgt = (game.get_card_by_id(_tid)
                            if isinstance(_tid, int) and _tid > 0 else None)
                    if _tgt is not None:
                        _audit_check("601.2c/target_zone",
                                     _tgt.zone != "graveyard",
                                     f"{card.name} cast at {_tgt.name} in a "
                                     f"graveyard; its target is a permanent",
                                     game=game)
            _audit_targets_admitted(game, card, targets, player_idx)
            # CR 202.3e: a spell target is within the printed mana-value
            # bound at its mana value on the stack.
            _audit_spell_targets_mana_value(game, card, targets)
            # CR 105.2: a target has the colours its qualifier names.
            _audit_targets_color(game, card, targets)

        # ── Splice onto Arcane: when casting an Arcane spell, splice cards
        # from hand that have splice_cost. Pay splice cost, add their effects,
        # spliced card stays in hand. ──
        if 'Arcane' in template.subtypes and not free_cast:
            for sc in list(player.hand):
                if sc.instance_id == card.instance_id:
                    continue
                splice = sc.template.splice_cost
                if not splice:
                    continue
                # splice is a ManaCost — apply cost reduction to generic portion
                from . import rules_query
                reduction = rules_query.cost_delta(game, player_idx, sc.template)
                from .mana import ManaCost as MC
                effective_splice = MC(
                    generic=max(0, splice.generic - reduction),
                    white=splice.white, blue=splice.blue, black=splice.black,
                    red=splice.red, green=splice.green, colorless=splice.colorless,
                )
                available_mana = player.mana_pool.total() + player.untapped_mana_capacity()
                if available_mana >= effective_splice.cmc:
                    if not game.tap_lands_for_mana(player_idx, effective_splice,
                                                   sc.template.name):
                        continue
                    stack_item.spliced.append(sc.template)
                    game.log.append(f"T{game.display_turn} P{player_idx+1}: "
                                   f"  Splice {sc.name} onto {card.name}")

        # CR 601.2b / 700.2a: a modal spell's modes are chosen as it is
        # cast, among those its chosen targets allow; then the player each
        # chosen mode targets (CR 601.2c).
        from . import modal_spell
        if modal_spell.in_scope(template):
            stack_item.modes_chosen = modal_spell.choose_modes(
                game, card, player_idx, stack_item.targets, x_value)
            stack_item.mode_players = modal_spell.choose_mode_players(
                game, card, player_idx, stack_item.modes_chosen, x_value)

        game.stack.push(stack_item)
        player.spells_cast_this_turn += 1
        from .rules_query import spell_kind
        player.spells_cast_this_turn_kinds.append(spell_kind(template))
        game._global_storm_count += 1

        # ── A permanent's cast-triggered counter (CR 603.2, 701.6) ──
        # One predicate, `cast_counters`, decides it here AND answers the
        # AI's resolution-probability query (`lock_that_counters`), so the
        # engine's ruling and the caster's valuation cannot disagree. Every
        # permanent whose counter names this cast triggers; the first to
        # resolve counters it.
        stack_item.mana_spent = getattr(game, "mana_paid_total", 0) - paid_before
        locks = CastManager.cast_counters(
            game, player_idx, template, stack_item.mana_value,
            stack_item.mana_spent, stack_item.colors_spent)
        CastManager._spend_once_each_turn(game, locks)
        lock = locks[0] if locks else None
        from . import rules_query as _rq
        if lock is not None and not _rq.can_be_countered(game, stack_item):
            # CR 101.2: the counter triggers -- a once-each-turn one is
            # spent -- and does nothing to a spell that can't be countered.
            game.log.append(f"T{game.display_turn}: {card.name} can't be "
                            f"countered ({lock.name})")
            lock = None
        if lock is not None:
            # CR 603.3: a spell countered as it is cast has still been cast;
            # every cast trigger it names triggers -- the watchers' (the
            # carrier's, prowess-like, an ordinal head's) and its own. They
            # trigger at the cast event, while the spell is on the stack
            # (CR 601.2i, 603.2), so the pass runs before the counter moves
            # it: a graveyard-homed ability of the spell's own card does not
            # see its own cast (CR 113.6k).
            CastManager._cast_trigger_pass(game, player_idx, card)
            _audit_cast_trigger_pass(game, card)
            opp_idx = lock.controller
            charge = lock.other_counters.get("charge", 0)
            # The spell's own stack object, wherever the pass left it (a
            # trigger it set off may sit above it).
            item = stack_item
            game.stack.remove(stack_item)
            # A countered spell "would be put into a graveyard from the
            # stack" — the one owner of that zone move applies the
            # alternate-cast replacements (a flashbacked spell is exiled,
            # CR 702.33a).  Appending straight to the graveyard let the
            # same Lava Dart be flashed back three times into one Chalice
            # (2026-09-08).
            from .spell_resolution import ResolutionManager
            ResolutionManager._move_countered_stack_item(game, item, card)
            label = (f" (X={charge})" if lock.template.cast_counter[1]
                     == "mana_value_equals_charge" else "")
            game.log.append(
                f"T{game.display_turn} P{opp_idx+1}: "
                f"{lock.name}{label} counters {card.name}")
            # The cast triggers that use the stack go on it (storm, cascade).
            CastManager.put_cast_triggers(game, stack_item)
            _audit_cascade_triggers_on_cast(game, card)
            _audit_cast_counter(game, card, stack_item)
            return True

        dash_label = " (Dash)" if dashed else ""
        x_label = f" (X={x_value})" if x_value > 0 else ""
        cost_parts = []
        mc = card.template.mana_cost
        if x_value > 0:
            x_info = template.x_cost_data or {}
            actual_paid = x_value * x_info.get("multiplier", 1)
            cost_parts.append(str(actual_paid))
        elif mc.generic > 0:
            cost_parts.append(str(mc.generic))
        cost_parts.extend('W' * mc.white + 'U' * mc.blue + 'B' * mc.black + 'R' * mc.red + 'G' * mc.green)
        cost_str = ''.join(cost_parts) if cost_parts else '0'
        game.log.append(f"T{game.display_turn} P{player_idx+1}: Cast {card.name} ({cost_str}){dash_label}{x_label}")

        CastManager._cast_trigger_pass(game, player_idx, card)
        _audit_cast_trigger_pass(game, card)

        # CR 601.2i, 603.3: what triggered while the spell was being cast
        # (a madness card discarded for its additional cost) goes on the
        # stack above it once it is cast.
        game.stack.below_waiting_triggers(stack_item, stack_depth)
        # CR 603.3, 702.85a: the cast triggers that go on the stack above
        # the spell (cascade).
        CastManager.put_cast_triggers(game, stack_item)
        _audit_cascade_triggers_on_cast(game, card)
        _audit_cast_counter(game, card, stack_item)
        return True


